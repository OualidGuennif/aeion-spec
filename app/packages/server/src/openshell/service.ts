// Spec: knowledge/components/openshell.md

import {
  existsSync,
  lstatSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { basename, join, resolve } from "node:path";
import {
  MAX_UPLOAD_BYTES,
  type OpenShellScanSummary,
  type SessionMode,
} from "@aeion-spec/shared";
import { ConcurrencyGate, TooManyRequestsError } from "../auth/limits.ts";
import { inviteWorkspaceExists } from "../db/repository.ts";

const REPO_ROOT = resolve(import.meta.dir, "../../../../..");
const PYTHON_BIN = resolve(REPO_ROOT, ".venv/bin/python");
const QUARANTINE_PY = resolve(REPO_ROOT, "app/openshell/quarantine.py");
const SANDBOX_PY = resolve(REPO_ROOT, "app/openshell/sandbox.py");
const PERSISTENT_WORKSPACES = resolve(
  REPO_ROOT,
  "app/.aeion/openshell/workspaces",
);

interface QuarantineResult {
  totalBytes: number;
  fileCount: number;
  quarantinedCount: number;
  redactedSecretsCount: number;
  rejectedEntries: string[];
  rootDigest: string;
  files: Record<string, string>;
}

interface ProbeResult {
  mode: "openshell" | "docker-hardened" | "quarantine-readonly";
  openshellGatewayReady: boolean;
  dockerReady: boolean;
  networkMode: "none";
  landlockActive: boolean;
}

interface SnapshotEntry {
  sessionMode: SessionMode;
  ownerSessionId: string;
  files: Record<string, string>;
  summary: OpenShellScanSummary;
  // The helper output these files were parsed from was decoded to a UTF-16 string (see snapshotBytes).
  utf16Text: boolean;
}

// Volatile in-memory workspace storage keyed by projectId.
// Used for invite sessions (never persisted to disk) and fast read-only slice queries.
const snapshotRegistry = new Map<string, SnapshotEntry & { bytes: number }>();

// All invite snapshots together stay under one RAM budget, whatever the number of sessions.
export const INVITE_SNAPSHOT_BUDGET_BYTES = 512 * 1024 * 1024;
let inviteSnapshotBytesUsed = 0;

export function inviteSnapshotBytes(): number {
  return inviteSnapshotBytesUsed;
}

// JavaScriptCore keeps a string at 1 byte per character only when none is above U+00FF, otherwise at 2
// bytes per UTF-16 code unit: one such character doubles the whole string.
const ABOVE_LATIN1 = /[^\u0000-\u00ff]/;
// Bun decodes UTF-8 to a 1-byte string only when every byte is ASCII; one other character, even a Latin-1
// one, makes the whole decoded text UTF-16, and JSON.parse then keeps every string from it at 2 bytes per
// code unit, ASCII ones included (measured with Bun 1.4.4: a 50 M-character ASCII value took 48.6 MiB
// parsed from an ASCII text, and 96.7 MiB when the same text also held one "é" or "€").
const NON_ASCII = /[^\u0000-\u007f]/;

function inMemoryBytes(text: string, utf16Text: boolean): number {
  return utf16Text || ABOVE_LATIN1.test(text) ? 2 * text.length : text.length;
}

// Counted at their in-memory size, not their UTF-8 size, so the budget bounds the RAM they take: 2 bytes
// per code unit for every string of a result decoded as UTF-16, and per string otherwise.
function snapshotBytes(files: Record<string, string>, utf16Text: boolean): number {
  let total = 0;
  for (const [path, text] of Object.entries(files)) {
    total += inMemoryBytes(path, utf16Text) + inMemoryBytes(text, utf16Text);
  }
  return total;
}

function dropSnapshot(projectId: string): void {
  const entry = snapshotRegistry.get(projectId);
  if (!entry) return;
  inviteSnapshotBytesUsed -= entry.bytes;
  snapshotRegistry.delete(projectId);
}

const MIB = 1024 * 1024;

// The most an invite import's helper may write to stdout; the helper stops itself first, at its share.
export const MAX_INVITE_IMPORT_OUTPUT_BYTES = 40 * MIB;
// Left out of the helper's share for the result's counts, digest and at most 100 rejected entries.
const HELPER_METADATA_BYTES = 1 * MIB;
const MAX_HELPER_STDERR_BYTES = 1 * MIB;
// The data segment of an invite import's helper, set by the kernel (RLIMIT_DATA); a git clone inherits it.
export const MAX_INVITE_HELPER_MEMORY_BYTES = 256 * MIB;

// The RAM of one invite import, and the gate below runs one at a time: the request body as the form
// parser buffers it (<= 106 MiB, read through readUploadFormWithin, never copied a second time), the
// parsed file and its byte copy (<= 100 MiB each); the helper (<= 256 MiB, kernel-enforced); its stdout
// read by the server (<= 40 MiB, briefly twice while joined), then the decoded text and the parsed files
// (at most 2 bytes per character each, <= 80 MiB each). Their sum, about 0.8 GiB, bounds the import in
// flight before garbage collection. A queued upload's body is not read until its turn: Bun holds it
// back from the client (backpressure), so the four waiting add no body bytes. With the 512 MiB budget
// of kept snapshots, invite RAM stays within about 1.3 GiB in all.
const inviteImportGate = new ConcurrencyGate(1, 4);
// Invite sessions with an import queued or running: one each, so that one session cannot fill the queue.
const inviteImportSessions = new Set<string>();

/**
 * Runs one invite import: at most one at a time with four waiting, and one per invite session; past
 * either, throws TooManyRequestsError. The slot and the session mark are released however `task` ends.
 */
export async function runInviteImport<T>(ownerSessionId: string, task: () => Promise<T>): Promise<T> {
  if (inviteImportSessions.has(ownerSessionId)) {
    throw new TooManyRequestsError("An import is already in progress for this session; retry when it ends.", 5);
  }
  inviteImportSessions.add(ownerSessionId);
  try {
    return await inviteImportGate.run(task);
  } finally {
    inviteImportSessions.delete(ownerSessionId);
  }
}

/**
 * Keeps an invite snapshot in RAM, replacing the project's previous one. Throws TooManyRequestsError,
 * keeping nothing and leaving the previous snapshot, when the kept snapshots would pass the budget once
 * this one replaces the project's previous one.
 */
export function keepInviteSnapshot(projectId: string, entry: SnapshotEntry): void {
  const bytes = snapshotBytes(entry.files, entry.utf16Text);
  const replacedBytes = snapshotRegistry.get(projectId)?.bytes ?? 0;
  // Net of the replaced snapshot: a smaller re-import is kept even when the budget is nearly full.
  if (inviteSnapshotBytesUsed - replacedBytes + bytes > INVITE_SNAPSHOT_BUDGET_BYTES) {
    throw new TooManyRequestsError("Invite import capacity reached; try again later or sign in.", 60);
  }
  dropSnapshot(projectId);
  snapshotRegistry.set(projectId, { ...entry, bytes });
  inviteSnapshotBytesUsed += bytes;
}

// The GitHub clone alone may take 90 s; the walk and the scrub get the rest.
const HELPER_TIMEOUT_MS = 180_000;

/**
 * Reads a helper's output as UTF-8, at most `maxBytes`. Past that it calls `onOverflow` (the caller
 * stops the helper), cancels the stream and throws PayloadTooLargeError.
 */
export async function readHelperOutput(
  stream: ReadableStream<Uint8Array>,
  maxBytes: number,
  onOverflow: () => void,
): Promise<string> {
  const reader = stream.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maxBytes) {
        onOverflow();
        await reader.cancel().catch(() => undefined);
        throw new PayloadTooLargeError(
          `OpenShell helper output exceeds the ${maxBytes / MIB} MiB limit; nothing was kept.`,
        );
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  const joined = Buffer.concat(chunks, total);
  // The chunks go before decoding, so the bytes are held once while the text is built.
  chunks.length = 0;
  return joined.toString("utf8");
}

/** A helper's parsed result, and whether its stdout was decoded to a UTF-16 string (see snapshotBytes). */
interface HelperRun<T> {
  result: T;
  utf16Text: boolean;
}

async function runPythonScript<T>(
  script: string,
  payload: Record<string, unknown>,
  maxStdoutBytes = Number.POSITIVE_INFINITY,
): Promise<HelperRun<T>> {
  const proc = Bun.spawn([PYTHON_BIN, script], {
    stdin: "pipe",
    stdout: "pipe",
    stderr: "pipe",
  });
  proc.stdin.write(JSON.stringify(payload));
  proc.stdin.end();
  // A hostile archive can keep the helper decompressing; past the deadline it is killed, never awaited.
  let timedOut = false;
  const deadline = setTimeout(() => {
    timedOut = true;
    proc.kill();
  }, HELPER_TIMEOUT_MS);
  const stopHelper = () => proc.kill();
  let stdout: string;
  let stderr: string;
  let code: number;
  try {
    [stdout, stderr, code] = await Promise.all([
      readHelperOutput(proc.stdout, maxStdoutBytes, stopHelper),
      readHelperOutput(proc.stderr, MAX_HELPER_STDERR_BYTES, stopHelper),
      proc.exited,
    ]);
  } catch (err) {
    // An output past its cap fails the run; the helper is gone before the error leaves.
    proc.kill();
    await proc.exited;
    throw err;
  } finally {
    clearTimeout(deadline);
  }
  if (timedOut) {
    throw new Error(`OpenShell helper stopped after ${HELPER_TIMEOUT_MS / 1000} s.`);
  }
  if (code !== 0 && !stdout.trim()) {
    throw new Error(`OpenShell helper failed (${code}): ${stderr}`);
  }
  return { result: parseHelperResult<T>(stdout, code), utf16Text: NON_ASCII.test(stdout) };
}

/**
 * Reads a helper's stdout. A failed helper may have stopped part-way through its result: its own error
 * line then follows on a line of its own, and anything else becomes a plain helper failure, never a
 * JSON parse error carrying the output.
 */
export function parseHelperResult<T>(stdout: string, code: number): T {
  const parsed = (code === 0 ? JSON.parse(stdout) : parseFailedHelperOutput(stdout, code)) as T & { error?: string };
  if (parsed && typeof parsed === "object" && "error" in parsed && parsed.error) {
    throw new Error(parsed.error);
  }
  return parsed;
}

function parseFailedHelperOutput(stdout: string, code: number): unknown {
  const failed = new Error(`OpenShell helper failed (${code}); its result could not be read.`);
  for (const text of [stdout, stdout.slice(stdout.lastIndexOf("\n") + 1)]) {
    try {
      const parsed = JSON.parse(text) as { error?: unknown };
      // A failed helper's only usable answer is its error line.
      if (parsed && typeof parsed === "object" && typeof parsed.error === "string") return parsed;
    } catch {
      // Not JSON: the next candidate, then the plain failure.
    }
  }
  throw failed;
}

// The runtime does not change between requests; probing spawns Python, so reuse a recent answer.
const PROBE_TTL_MS = 30_000;
let probeCache: { at: number; result: Promise<ProbeResult> } | null = null;

export async function probeOpenShellRuntime(): Promise<ProbeResult> {
  if (probeCache && Date.now() - probeCache.at < PROBE_TTL_MS) return probeCache.result;
  const result = runPythonScript<ProbeResult>(SANDBOX_PY, { action: "probe" }).then((run) => run.result);
  probeCache = { at: Date.now(), result };
  // A failed probe is not cached, so the next call retries.
  result.catch(() => {
    if (probeCache?.result === result) probeCache = null;
  });
  return result;
}

export async function readBoundedUploadBytes(
  file: Blob,
): Promise<Uint8Array> {
  if (file.size > MAX_UPLOAD_BYTES) {
    throw new PayloadTooLargeError(
      `Upload size (${file.size} bytes) exceeds strict 100 MiB ceiling (${MAX_UPLOAD_BYTES} bytes).`,
    );
  }
  // Each chunk is copied into one buffer of the file's size as it arrives: the chunks are never all held.
  const out = new Uint8Array(file.size);
  const reader = file.stream().getReader();
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (total + value.byteLength > out.byteLength) {
        await reader.cancel("Exceeded 100 MiB upload ceiling");
        throw new PayloadTooLargeError(
          `Upload aborted at byte ${total + value.byteLength}: exceeds strict 100 MiB ceiling.`,
        );
      }
      out.set(value, total);
      total += value.byteLength;
    }
  } finally {
    reader.releaseLock();
  }
  return total === out.byteLength ? out : out.subarray(0, total);
}

// The most the upload route reads of a body: the 100 MiB archive, its multipart framing and slack. The
// server's maxRequestBodySize says the same, but does not apply to a request handed to app.handle.
export const MAX_UPLOAD_BODY_BYTES = 106 * MIB;
// The web client sends one part, `archive`; the parser builds every part before the route looks at it.
export const MAX_UPLOAD_FORM_PARTS = 4;
// An invite upload holds the one import slot while its body arrives, so the whole read has a deadline.
export const INVITE_UPLOAD_BODY_DEADLINE_MS = 120_000;
let inviteUploadBodyDeadlineMs = INVITE_UPLOAD_BODY_DEADLINE_MS;

/** The deadline of an invite upload's body read: 120 s, unless a test changed it. */
export function inviteUploadDeadlineMs(): number {
  return inviteUploadBodyDeadlineMs;
}

/** Sets the deadline inviteUploadDeadlineMs returns; no argument restores 120 s. */
export function setInviteUploadDeadlineForTests(ms = INVITE_UPLOAD_BODY_DEADLINE_MS): void {
  inviteUploadBodyDeadlineMs = ms;
}

// RFC 2046: 1 to 70 characters from this set, the last one not a space.
const MULTIPART_BOUNDARY = /^[0-9A-Za-z'()+_,\-./:=? ]{0,69}[0-9A-Za-z'()+_,\-./:=?]$/;

/** The boundary of a `multipart/form-data` content type, or null for any other type or an invalid boundary. */
function multipartBoundary(contentType: string | null): string | null {
  const [mediaType, ...params] = (contentType ?? "").split(";");
  if (mediaType!.trim().toLowerCase() !== "multipart/form-data") return null;
  const boundaries = params
    .map((param) => param.trim())
    .filter((param) => param.slice(0, param.indexOf("=")).trim().toLowerCase() === "boundary")
    .map((param) => param.slice(param.indexOf("=") + 1).trim());
  // A second boundary parameter is ambiguous: refused rather than guessed.
  if (boundaries.length !== 1) return null;
  let boundary = boundaries[0]!;
  if (boundary.length >= 2 && boundary.startsWith('"') && boundary.endsWith('"')) boundary = boundary.slice(1, -1);
  return MULTIPART_BOUNDARY.test(boundary) ? boundary : null;
}

const LF = 0x0a;
const CR = 0x0d;
const SPACE = 0x20;
const TAB = 0x09;
const DASH = 0x2d;

/**
 * Counts the delimiter lines of a multipart body as it streams. RFC 2046 puts a delimiter at the start
 * of a line (`CRLF--boundary`, or `--boundary` opening the body), followed by optional spaces and CRLF,
 * or by `--` for the close. A `--boundary` in a part's bytes, a zip's for one, is content, not a
 * delimiter. So an occurrence counts when it is at the start of a line (after LF, CRLF included) or
 * followed by CR, LF, a space, a tab or `--`: a superset of the RFC's delimiters, and of looser
 * parsers' (bare LF, a delimiter not after a line break), so the count never falls below the parts the
 * form parser builds. Delimiters after the close count too: a parser may read up to the last one.
 * A boundary cut between two chunks, or whose next bytes are still to come, is judged once they arrive,
 * and counted once.
 */
export class MultipartDelimiterCounter {
  count = 0;
  private readonly dashBoundary: Buffer;
  // The bytes not yet judged, after the one byte before them (which tells a line start). The body's
  // start is a line start: the window starts with a virtual LF.
  private window = Buffer.from([LF]);
  // Where in `window` the next occurrence may start: 0 before any byte, then 1.
  private from = 0;

  constructor(boundary: string) {
    this.dashBoundary = Buffer.from(`--${boundary}`);
  }

  /** Counts the delimiters `chunk` completes; bytes it cannot judge yet are kept, at most 74. */
  push(chunk: Uint8Array): void {
    this.scan(Buffer.concat([this.window, chunk]), false);
  }

  /** At the end of the body: a boundary still waiting for its next bytes counts. */
  finish(): void {
    this.scan(this.window, true);
  }

  private scan(window: Buffer, final: boolean): void {
    const length = this.dashBoundary.length;
    // Every occurrence starting before `keep` is judged. One starting past the window's last `length`
    // bytes may still be cut by its end.
    let keep = Math.max(this.from, window.length - length);
    for (let at = window.indexOf(this.dashBoundary, this.from); at !== -1; at = window.indexOf(this.dashBoundary, at + 1)) {
      const verdict = this.isDelimiter(window, at, final);
      if (verdict === undefined) {
        keep = at;
        break;
      }
      if (verdict) this.count += 1;
      keep = Math.max(keep, at + 1);
    }
    // The byte before `keep` is kept to judge the occurrence that may start there.
    const start = Math.max(0, keep - 1);
    this.window = Buffer.from(window.subarray(start));
    this.from = keep - start;
  }

  /** Whether the occurrence at `at` is a delimiter; undefined when that depends on bytes still to come. */
  private isDelimiter(window: Buffer, at: number, final: boolean): boolean | undefined {
    // `at` is at least 1: the window always holds the byte before an occurrence.
    if (window[at - 1] === LF) return true;
    const next = at + this.dashBoundary.length;
    if (next >= window.length) return final ? true : undefined;
    const byte = window[next];
    if (byte === CR || byte === LF || byte === SPACE || byte === TAB) return true;
    if (byte !== DASH) return false;
    if (next + 1 >= window.length) return final ? true : undefined;
    return window[next + 1] === DASH;
  }
}

function tooManyFields(): Error {
  return new Error("Upload form has too many fields; nothing was kept.");
}

/**
 * Parses a multipart upload whose body must stay within `maxBytes` and `MAX_UPLOAD_FORM_PARTS` parts,
 * and arrive within `deadlineMs` when that is a finite number (null: no deadline). Anything but
 * `multipart/form-data` with a valid boundary is refused with a 415 before the body is read. The body
 * passes through to the form parser without a copy of its own; past a bound the source is cancelled,
 * so nothing more is read, and the read fails with a 408 (deadline), a 413 (size) or a 400 (parts). A
 * body that is not valid multipart is a 400 too.
 */
export async function readUploadFormWithin(
  request: Request,
  deadlineMs: number | null,
  maxBytes = MAX_UPLOAD_BODY_BYTES,
): Promise<FormData> {
  const boundary = multipartBoundary(request.headers.get("content-type"));
  if (boundary === null) {
    request.body?.cancel().catch(() => undefined);
    throw new UnsupportedMediaTypeError("Upload must be multipart/form-data.");
  }
  if (!request.body) throw new Error("Missing multipart upload body.");
  const reader = request.body.getReader();
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  let failure: Error | null = null;
  let complete = false;
  // The first bound passed wins; the parser then sees an errored stream and the source is cancelled. A
  // body read in full is not failed afterwards, while the parser finishes.
  const stop = (err: Error) => {
    if (failure || complete) return;
    failure = err;
    controller.error(err);
    reader.cancel(err.message).catch(() => undefined);
  };
  // Every part starts with one delimiter and the close adds one.
  const delimiters = new MultipartDelimiterCounter(boundary);
  let total = 0;
  const bounded = new ReadableStream<Uint8Array>({
    start(c) {
      controller = c;
    },
    async pull(c) {
      const { done, value } = await reader.read();
      // A read that ends because the source was cancelled is not a finished body.
      if (failure) return;
      if (done) {
        // A boundary in the body's last bytes is judged now, before the parser sees the end.
        delimiters.finish();
        if (delimiters.count > MAX_UPLOAD_FORM_PARTS + 1) {
          stop(tooManyFields());
          return;
        }
        complete = true;
        c.close();
        return;
      }
      total += value.byteLength;
      if (total > maxBytes) {
        stop(new PayloadTooLargeError(`Upload exceeds the ${maxBytes / MIB} MiB body limit; nothing was kept.`));
        return;
      }
      delimiters.push(value);
      if (delimiters.count > MAX_UPLOAD_FORM_PARTS + 1) {
        stop(tooManyFields());
        return;
      }
      c.enqueue(value);
    },
    cancel(reason) {
      reader.cancel(reason).catch(() => undefined);
    },
  });
  // setTimeout treats Infinity as 0: only a finite deadline sets a timer.
  const deadline =
    deadlineMs !== null && Number.isFinite(deadlineMs)
      ? setTimeout(
          () => stop(new RequestTimeoutError(`Upload did not finish within ${deadlineMs / 1000} s; nothing was kept.`)),
          deadlineMs,
        )
      : undefined;
  try {
    // The parser gets a header rebuilt from the checked boundary, never the client's own value.
    const contentType = `multipart/form-data; boundary="${boundary}"`;
    return await new Response(bounded, { headers: { "content-type": contentType } }).formData();
  } catch (err) {
    if (failure) throw failure;
    // The parser's own error is a TypeError, which would read as a server fault.
    throw new Error("Upload body is not valid multipart form data.", { cause: err });
  } finally {
    clearTimeout(deadline);
  }
}

// Payload limits for one helper run: invite imports are capped, authenticated imports are not.
function helperLimits(invite: boolean): { maxOutputBytes: number | null; maxMemoryBytes: number | null } {
  return {
    maxOutputBytes: invite ? MAX_INVITE_IMPORT_OUTPUT_BYTES - HELPER_METADATA_BYTES : null,
    maxMemoryBytes: invite ? MAX_INVITE_HELPER_MEMORY_BYTES : null,
  };
}

/**
 * Quarantines an uploaded archive and keeps its snapshot. It never takes the invite import gate: an
 * invite caller already holds it (the upload route takes it before reading the body), and a second
 * wait on a one-slot gate would never end.
 */
export async function ingestUploadedArchive(params: {
  projectId: string;
  sessionMode: SessionMode;
  ownerSessionId: string;
  filename: string;
  archiveBytes: Uint8Array;
}): Promise<OpenShellScanSummary> {
  if (params.archiveBytes.byteLength > MAX_UPLOAD_BYTES) {
    throw new PayloadTooLargeError("Archive exceeds strict 100 MiB ceiling.");
  }
  const invite = params.sessionMode === "invite";
  const tempDir = mkdtempSync(join(tmpdir(), "aeion-quarantine-"));
  try {
    const safeName = basename(params.filename).replace(/[^a-zA-Z0-9._-]/g, "_") || "upload.zip";
    const tempArchive = join(tempDir, safeName);
    writeFileSync(tempArchive, params.archiveBytes, { mode: 0o600 });
    const run = await runPythonScript<QuarantineResult>(
      QUARANTINE_PY,
      { action: "quarantine_archive", archivePath: tempArchive, filename: safeName, ...helperLimits(invite) },
      invite ? MAX_INVITE_IMPORT_OUTPUT_BYTES : undefined,
    );
    return await registerQuarantinedSource({
      projectId: params.projectId,
      sessionMode: params.sessionMode,
      ownerSessionId: params.ownerSessionId,
      sourceKind: "upload",
      quarantine: run.result,
      utf16Text: run.utf16Text,
    });
  } finally {
    rmSync(tempDir, { recursive: true, force: true });
  }
}

/** Clones and quarantines a GitHub repository and keeps its snapshot; an invite import takes the gate here. */
export async function ingestGithubSource(params: {
  projectId: string;
  sessionMode: SessionMode;
  ownerSessionId: string;
  sourceKind: "github_public" | "github_private";
  repoUrl: string;
  githubToken?: string;
}): Promise<OpenShellScanSummary> {
  const invite = params.sessionMode === "invite";
  const ingest = async () => {
    if (params.githubToken) {
      await verifyGithubTokenScope(params.repoUrl, params.githubToken);
    }
    const run = await runPythonScript<QuarantineResult>(
      QUARANTINE_PY,
      {
        action: "quarantine_github",
        repoUrl: params.repoUrl,
        token: params.githubToken ?? null,
        ...helperLimits(invite),
      },
      invite ? MAX_INVITE_IMPORT_OUTPUT_BYTES : undefined,
    );
    return registerQuarantinedSource({
      projectId: params.projectId,
      sessionMode: params.sessionMode,
      ownerSessionId: params.ownerSessionId,
      sourceKind: params.sourceKind,
      quarantine: run.result,
      utf16Text: run.utf16Text,
    });
  };
  return invite ? runInviteImport(params.ownerSessionId, ingest) : ingest();
}

async function verifyGithubTokenScope(
  repoUrl: string,
  token: string,
): Promise<void> {
  const match = repoUrl
    .trim()
    .match(/^https:\/\/github\.com\/([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+?)(?:\.git)?\/?$/);
  if (!match) {
    throw new Error("Invalid GitHub URL format.");
  }
  if (process.env.AEION_SKIP_GITHUB_API === "1") return;
  const owner = match[1]!;
  const repo = match[2]!;
  const res = await fetch(`https://api.github.com/repos/${owner}/${repo}`, {
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/vnd.github+json",
      "User-Agent": "aeion-spec-vault-check/0.3",
    },
  });
  if (!res.ok) {
    throw new Error(
      `GitHub token could not read ${owner}/${repo} (HTTP ${res.status}). Ensure at least read-only Contents permission.`,
    );
  }
}

async function registerQuarantinedSource(params: {
  projectId: string;
  sessionMode: SessionMode;
  ownerSessionId: string;
  sourceKind: "upload" | "github_public" | "github_private";
  quarantine: QuarantineResult;
  utf16Text: boolean;
}): Promise<OpenShellScanSummary> {
  const { projectId, sessionMode, ownerSessionId, sourceKind, quarantine, utf16Text } = params;
  const probe =
    sessionMode === "invite"
      ? await probeOpenShellRuntime()
      : (
          await runPythonScript<ProbeResult>(SANDBOX_PY, {
            action: "materialize",
            projectId,
            files: quarantine.files,
            rootDigest: quarantine.rootDigest,
          })
        ).result;

  const summary: OpenShellScanSummary = {
    sandboxName: `aeion-spec-${projectId.slice(0, 12)}`,
    mode: probe.mode,
    networkMode: "none",
    landlockActive: probe.landlockActive,
    sourceKind,
    totalBytes: quarantine.totalBytes,
    fileCount: quarantine.fileCount,
    quarantinedCount: quarantine.quarantinedCount,
    redactedSecretsCount: quarantine.redactedSecretsCount,
    rejectedEntries: quarantine.rejectedEntries,
    rootDigest: quarantine.rootDigest,
    qualifiedAt: new Date().toISOString(),
  };

  // Invite files live only in RAM; an authenticated workspace was just written to disk by materialize.
  if (sessionMode === "invite") {
    // The session may have ended while the quarantine ran; its teardown already cleared this registry.
    if (!inviteWorkspaceExists(ownerSessionId)) {
      throw new Error("The invite session ended during the import; nothing was kept.");
    }
    keepInviteSnapshot(projectId, {
      sessionMode,
      ownerSessionId,
      files: quarantine.files,
      summary,
      utf16Text,
    });
  } else {
    dropSnapshot(projectId);
  }
  return summary;
}

export function clearInviteSandboxes(ownerSessionId: string): void {
  for (const [projectId, entry] of snapshotRegistry.entries()) {
    if (entry.ownerSessionId === ownerSessionId) dropSnapshot(projectId);
  }
}

export function inviteSandboxCount(): number {
  return snapshotRegistry.size;
}

function memoryFile(projectId: string, relPath: string): string | undefined {
  const mem = snapshotRegistry.get(projectId);
  // Own keys only: a path like "constructor" must not resolve to an inherited property.
  return mem && Object.hasOwn(mem.files, relPath) ? mem.files[relPath] : undefined;
}

function diskFile(projectId: string, relPath: string): string | undefined {
  const baseDir = resolve(PERSISTENT_WORKSPACES, projectId);
  const wsPath = resolve(baseDir, relPath);
  if (wsPath.startsWith(`${baseDir}/`) && existsSync(wsPath) && lstatSync(wsPath).isFile()) {
    return readFileSync(wsPath, "utf8");
  }
  return undefined;
}

function walkPersistentWorkspace(projectId: string): string[] {
  const baseDir = resolve(PERSISTENT_WORKSPACES, projectId);
  if (!existsSync(baseDir)) return [];
  const results: string[] = [];
  const visit = (dir: string, relPrefix: string) => {
    for (const name of readdirSync(dir).sort()) {
      const full = join(dir, name);
      const st = lstatSync(full);
      if (st.isSymbolicLink()) continue;
      const rel = relPrefix ? `${relPrefix}/${name}` : name;
      if (st.isDirectory()) {
        visit(full, rel);
      } else if (st.isFile()) {
        results.push(rel);
      }
    }
  };
  visit(baseDir, "");
  return results;
}

export function listSandboxFiles(projectId: string): string[] {
  const mem = snapshotRegistry.get(projectId);
  if (mem) return Object.keys(mem.files).sort();
  return walkPersistentWorkspace(projectId);
}

export function readSandboxSlice(
  projectId: string,
  relPath: string,
  startLine = 1,
  endLine = 120,
): { path: string; content: string; totalLines: number } | null {
  const text = snapshotRegistry.has(projectId)
    ? memoryFile(projectId, relPath)
    : diskFile(projectId, relPath);
  if (text === undefined) return null;
  const lines = text.split("\n");
  const from = Math.max(1, startLine) - 1;
  const to = Math.min(lines.length, Math.max(from + 1, endLine));
  return {
    path: relPath,
    totalLines: lines.length,
    content: lines
      .slice(from, to)
      .map((l, i) => `${from + i + 1}: ${l}`)
      .join("\n"),
  };
}

export function searchSandboxFiles(
  projectId: string,
  pattern: string,
): Array<{ path: string; line: number; text: string }> {
  if (!pattern.trim()) return [];
  const q = pattern.toLowerCase();
  const hits: Array<{ path: string; line: number; text: string }> = [];
  const mem = snapshotRegistry.get(projectId);
  const paths = mem ? Object.keys(mem.files).sort() : walkPersistentWorkspace(projectId);
  for (const path of paths) {
    const text = mem ? memoryFile(projectId, path) : diskFile(projectId, path);
    if (text === undefined) continue;
    const lines = text.split("\n");
    for (let i = 0; i < lines.length; i++) {
      if (lines[i]!.toLowerCase().includes(q)) {
        hits.push({ path, line: i + 1, text: lines[i]!.slice(0, 160) });
        if (hits.length >= 40) return hits;
      }
    }
  }
  return hits;
}

export class PayloadTooLargeError extends Error {
  readonly status = 413;
}

export class RequestTimeoutError extends Error {
  readonly status = 408;
}

export class UnsupportedMediaTypeError extends Error {
  readonly status = 415;
}
