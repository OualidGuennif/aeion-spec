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
import { TooManyRequestsError } from "../auth/limits.ts";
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

function snapshotBytes(files: Record<string, string>): number {
  let total = 0;
  for (const [path, text] of Object.entries(files)) {
    total += Buffer.byteLength(path, "utf8") + Buffer.byteLength(text, "utf8");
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

// The RAM one invite import can hold at its peak, with the output cap C. While the helper runs, it holds
// at most 4 bytes per kept character (CPython str; every character costs at least 1 output byte) and the
// server the stdout read so far (C). Once it exits, the server holds the decoded text (2C, UTF-16) and
// the parsed files (2C). 48 MiB covers the interpreter, one file being scrubbed and the output chunks.
// Two invite imports in flight still fit the budget.
export const INVITE_IMPORT_PEAK_BYTES = 5 * MAX_INVITE_IMPORT_OUTPUT_BYTES + 48 * MIB;
let inviteImportBytesReserved = 0;

export function inviteImportBytesReservedNow(): number {
  return inviteImportBytesReserved;
}

/** Worst-case RAM held for one invite import in flight; released once, by keep or by the caller. */
export interface ImportReservation {
  bytes: number;
  open: boolean;
}

/**
 * Reserves an import's peak RAM for `projectId` before its helper starts. When kept snapshots, other
 * reservations and this one would pass the budget, the project's own kept snapshot is released first if
 * that makes room; otherwise throws TooManyRequestsError and changes nothing.
 */
export function reserveInviteImport(projectId: string): ImportReservation {
  const free = INVITE_SNAPSHOT_BUDGET_BYTES - inviteSnapshotBytesUsed - inviteImportBytesReserved;
  if (free < INVITE_IMPORT_PEAK_BYTES) {
    const ownBytes = snapshotRegistry.get(projectId)?.bytes ?? 0;
    if (free + ownBytes < INVITE_IMPORT_PEAK_BYTES) {
      throw new TooManyRequestsError("Invite import capacity reached; try again later or sign in.", 60);
    }
    // A kept snapshot stays in RAM while the import runs, so it counts as free only once released.
    dropSnapshot(projectId);
  }
  inviteImportBytesReserved += INVITE_IMPORT_PEAK_BYTES;
  return { bytes: INVITE_IMPORT_PEAK_BYTES, open: true };
}

export function releaseInviteImport(reservation: ImportReservation | null): void {
  if (!reservation?.open) return;
  reservation.open = false;
  inviteImportBytesReserved -= reservation.bytes;
}

/**
 * Keeps an invite snapshot in RAM, replacing the project's previous one, and releases its reservation.
 * Throws TooManyRequestsError, keeping nothing and leaving the previous snapshot, when the real bytes
 * with other imports' reservations would pass the budget.
 */
export function keepInviteSnapshot(projectId: string, entry: SnapshotEntry, reservation: ImportReservation): void {
  const bytes = snapshotBytes(entry.files);
  // The reservation only admitted the import; the budget is enforced here, on the real bytes.
  releaseInviteImport(reservation);
  const replacedBytes = snapshotRegistry.get(projectId)?.bytes ?? 0;
  // A result within its reservation always fits: admission kept used + reserved within the budget.
  if (inviteSnapshotBytesUsed - replacedBytes + bytes + inviteImportBytesReserved > INVITE_SNAPSHOT_BUDGET_BYTES) {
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

async function runPythonScript<T>(
  script: string,
  payload: Record<string, unknown>,
  maxStdoutBytes = Number.POSITIVE_INFINITY,
): Promise<T> {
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
  const parsed = JSON.parse(stdout) as T & { error?: string };
  if (parsed && typeof parsed === "object" && "error" in parsed && parsed.error) {
    throw new Error(parsed.error);
  }
  return parsed;
}

// The runtime does not change between requests; probing spawns Python, so reuse a recent answer.
const PROBE_TTL_MS = 30_000;
let probeCache: { at: number; result: Promise<ProbeResult> } | null = null;

export async function probeOpenShellRuntime(): Promise<ProbeResult> {
  if (probeCache && Date.now() - probeCache.at < PROBE_TTL_MS) return probeCache.result;
  const result = runPythonScript<ProbeResult>(SANDBOX_PY, { action: "probe" });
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
  const reader = file.stream().getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > MAX_UPLOAD_BYTES) {
        await reader.cancel("Exceeded 100 MiB upload ceiling");
        throw new PayloadTooLargeError(
          `Upload aborted at byte ${total}: exceeds strict 100 MiB ceiling.`,
        );
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  const out = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return out;
}

export async function ingestUploadedArchive(params: {
  projectId: string;
  sessionMode: SessionMode;
  ownerSessionId: string;
  filename: string;
  archiveBytes: Uint8Array;
  // The upload route reserves before reading the body; without one, an invite import reserves here.
  reservation?: ImportReservation | null;
}): Promise<OpenShellScanSummary> {
  if (params.archiveBytes.byteLength > MAX_UPLOAD_BYTES) {
    throw new PayloadTooLargeError("Archive exceeds strict 100 MiB ceiling.");
  }
  // Reserve before the quarantine helper runs; a full budget refuses here.
  const invite = params.sessionMode === "invite";
  const ownReservation =
    params.reservation === undefined && invite ? reserveInviteImport(params.projectId) : null;
  try {
    const tempDir = mkdtempSync(join(tmpdir(), "aeion-quarantine-"));
    try {
      const safeName = basename(params.filename).replace(/[^a-zA-Z0-9._-]/g, "_") || "upload.zip";
      const tempArchive = join(tempDir, safeName);
      writeFileSync(tempArchive, params.archiveBytes, { mode: 0o600 });
      // An invite import's output is capped on both sides, so its peak stays within its reservation.
      const q = await runPythonScript<QuarantineResult>(
        QUARANTINE_PY,
        {
          action: "quarantine_archive",
          archivePath: tempArchive,
          filename: safeName,
          maxOutputBytes: invite ? MAX_INVITE_IMPORT_OUTPUT_BYTES - HELPER_METADATA_BYTES : null,
        },
        invite ? MAX_INVITE_IMPORT_OUTPUT_BYTES : undefined,
      );
      return await registerQuarantinedSource({
        projectId: params.projectId,
        sessionMode: params.sessionMode,
        ownerSessionId: params.ownerSessionId,
        sourceKind: "upload",
        quarantine: q,
        reservation: params.reservation ?? ownReservation,
      });
    } finally {
      rmSync(tempDir, { recursive: true, force: true });
    }
  } finally {
    releaseInviteImport(ownReservation);
  }
}

export async function ingestGithubSource(params: {
  projectId: string;
  sessionMode: SessionMode;
  ownerSessionId: string;
  sourceKind: "github_public" | "github_private";
  repoUrl: string;
  githubToken?: string;
}): Promise<OpenShellScanSummary> {
  // Reserve before the clone runs; a full budget refuses here.
  const invite = params.sessionMode === "invite";
  const reservation = invite ? reserveInviteImport(params.projectId) : null;
  try {
    if (params.githubToken) {
      await verifyGithubTokenScope(params.repoUrl, params.githubToken);
    }
    // An invite import's output is capped on both sides, so its peak stays within its reservation.
    const q = await runPythonScript<QuarantineResult>(
      QUARANTINE_PY,
      {
        action: "quarantine_github",
        repoUrl: params.repoUrl,
        token: params.githubToken ?? null,
        maxOutputBytes: invite ? MAX_INVITE_IMPORT_OUTPUT_BYTES - HELPER_METADATA_BYTES : null,
      },
      invite ? MAX_INVITE_IMPORT_OUTPUT_BYTES : undefined,
    );
    return await registerQuarantinedSource({
      projectId: params.projectId,
      sessionMode: params.sessionMode,
      ownerSessionId: params.ownerSessionId,
      sourceKind: params.sourceKind,
      quarantine: q,
      reservation,
    });
  } finally {
    releaseInviteImport(reservation);
  }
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
  reservation: ImportReservation | null;
}): Promise<OpenShellScanSummary> {
  const { projectId, sessionMode, ownerSessionId, sourceKind, quarantine, reservation } = params;
  const probe =
    sessionMode === "invite"
      ? await probeOpenShellRuntime()
      : await runPythonScript<ProbeResult>(SANDBOX_PY, {
          action: "materialize",
          projectId,
          files: quarantine.files,
          rootDigest: quarantine.rootDigest,
        });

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
    // Fail closed: an invite import is kept only against its open reservation.
    if (!reservation?.open) {
      throw new Error("The import has no memory reservation; nothing was kept.");
    }
    keepInviteSnapshot(projectId, {
      sessionMode,
      ownerSessionId,
      files: quarantine.files,
      summary,
    }, reservation);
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
