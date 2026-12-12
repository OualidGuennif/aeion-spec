// Spec: knowledge/components/aeion-engine.md
// Regression tests for the 2026-11-16 review: each test names the defect it pins down.

process.env.AEION_PERSISTENT_DB = ":memory:";
process.env.AEION_LLM = "mock";
process.env.AEION_SKIP_GITHUB_API = "1";

import { beforeEach, describe, expect, test } from "bun:test";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { buildDefaultMixer, inferVendorFamily, PROVIDER_CATALOG, resolveEnabledOpenCodeModel, type TableauCard } from "@aeion-spec/shared";
import { app } from "../src/app.ts";
import { parseCookieHeader } from "../src/auth/service.ts";
import { ReleaseNotActiveError, StoreRepository } from "../src/db/repository.ts";
import { ingestUploadedArchive, inviteSandboxCount, listSandboxFiles } from "../src/openshell/service.ts";
import { buildFeatureMarkdown, validateObservabilityMarkdown } from "../src/observability/exporter.ts";
import { buildGoldfishPrompt, checkSubmission, formatFlueFailure, readReviewVerdict } from "../src/relay/flue-runner.ts";
import { invalidateReview } from "../src/tableau/orchestrator.ts";
import { forwardApiRequest } from "../../web/src/lib/proxy.ts";
import { resetAuthLimitsForTests } from "../src/auth/limits.ts";

const REPO_ROOT = resolve(import.meta.dir, "../../../..");
const PYTHON_BIN = resolve(REPO_ROOT, ".venv/bin/python");

// Every test registers a user from one client key; the register window must not carry over.
beforeEach(() => {
  resetAuthLimitsForTests();
});

async function call(
  path: string,
  opts: { method?: string; body?: unknown; session?: string; csrf?: string; bearer?: string; cookie?: string } = {},
) {
  const headers = new Headers();
  if (opts.body !== undefined) headers.set("content-type", "application/json");
  if (opts.session) headers.set("x-aeion-session", opts.session);
  if (opts.csrf) {
    headers.set("x-aeion", "1");
    headers.set("x-csrf-token", opts.csrf);
  }
  if (opts.bearer) headers.set("authorization", `Bearer ${opts.bearer}`);
  if (opts.cookie) headers.set("cookie", opts.cookie);
  const res = await app.handle(
    new Request(`http://127.0.0.1${path}`, {
      method: opts.method ?? "GET",
      headers,
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    }),
  );
  const text = await res.text();
  let json: any = text;
  try {
    json = JSON.parse(text);
  } catch {
    // Plain text body.
  }
  return { status: res.status, json };
}

async function newUser(tag: string) {
  const reg = await call("/api/auth/register", {
    method: "POST",
    body: { email: `${tag}-${crypto.randomUUID()}@aeion.test`, password: "strong-passphrase-2026!", displayName: tag },
  });
  expect(reg.status).toBe(200);
  return {
    session: reg.json.sessionToken as string,
    csrf: reg.json.user.csrfToken as string,
    builder: reg.json.builderTokenPlain as string,
  };
}

async function newProject(u: { session: string; csrf: string }, name: string) {
  const res = await call("/api/projects", {
    method: "POST",
    session: u.session,
    csrf: u.csrf,
    body: { name, sourceKind: "empty", releaseVersion: "0.1.0" },
  });
  expect(res.status).toBe(200);
  return res.json.project as { id: string; slug: string };
}

// A card the swarm and the owner both approved, ready for its review (mock models).
async function satisfiedCard(u: { session: string; csrf: string }, projectId: string): Promise<string> {
  const created = await call(`/api/projects/${projectId}/cards`, {
    method: "POST",
    session: u.session,
    csrf: u.csrf,
    body: {
      title: "Idempotent settlement window",
      summary: "Prevent partial batch posting by rejecting duplicate settlement windows.",
      area: "security",
      phase: "P0",
      size: "L",
      writePaths: ["src/clearing/", "tests/clearing/"],
    },
  });
  const cardId = created.json.card.id as string;
  const opened = await call(`/api/projects/${projectId}/cards/${cardId}/move`, {
    method: "POST",
    session: u.session,
    csrf: u.csrf,
    body: { targetColumn: "goldfish_interview" },
  });
  const decision = opened.json.card.decisions[0];
  const turn = await call(`/api/projects/${projectId}/cards/${cardId}/interview`, {
    method: "POST",
    session: u.session,
    csrf: u.csrf,
    body: {
      message: "Settling the replay boundary.",
      decisionAnswers: [
        { decisionId: decision.id, chosenOption: decision.options[0], answerText: "Fail closed with 409." },
      ],
    },
  });
  expect(turn.json.card.goldfishSatisfied).toBe(true);
  const owner = await call(`/api/projects/${projectId}/cards/${cardId}/satisfy`, {
    method: "POST",
    session: u.session,
    csrf: u.csrf,
    body: { userSatisfied: true },
  });
  expect(owner.status).toBe(200);
  return cardId;
}

describe("Automated reviewer fails closed", () => {
  test("no submission, a bad verdict or a non-object never approves", () => {
    expect(readReviewVerdict(undefined, "looks fine").verdict).toBe("revise");
    expect(readReviewVerdict({ verdict: "lgtm", summary: "ok" }, "").verdict).toBe("revise");
    expect(readReviewVerdict("approve", "").verdict).toBe("revise");
    expect(readReviewVerdict({ verdict: "approve", summary: "clean" }, "").verdict).toBe("approve");
    expect(readReviewVerdict({ verdict: "block" }, "x").verdict).toBe("block");
  });

  test("the relay re-checks submissions against the declared schema", () => {
    const schemas = {
      submit_review: {
        type: "object",
        required: ["verdict", "summary"],
        properties: { verdict: { type: "string", enum: ["approve", "revise", "block"] }, summary: { type: "string" } },
      },
    };
    expect(checkSubmission(schemas, "submit_review", { verdict: "approve", summary: "s" }).ok).toBe(true);
    expect(checkSubmission(schemas, "submit_review", { verdict: "maybe", summary: "s" }).ok).toBe(false);
    expect(checkSubmission(schemas, "submit_review", { verdict: "approve" }).ok).toBe(false);
    expect(checkSubmission(schemas, "submit_review", ["approve"]).ok).toBe(false);
    expect(checkSubmission(schemas, "submit_other", {}).ok).toBe(false);
    expect(checkSubmission({}, "ask_owner", { question: "?" }).ok).toBe(true);
  });
});

describe("HTTP error mapping", () => {
  test("unknown route is 404, a schema violation is a short 422", async () => {
    expect((await call("/api/does-not-exist")).status).toBe(404);
    const u = await newUser("errors");
    const bad = await call("/api/projects", {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: { name: "x", sourceKind: "nope" },
    });
    expect(bad.status).toBe(422);
    expect(String(bad.json.error).length).toBeLessThan(300);
  });

  test("a malformed cookie escape is ignored instead of failing the request", async () => {
    expect(parseCookieHeader("a=%E0%A4%A; b=ok")).toEqual({ b: "ok" });
    const res = await call("/api/auth/session", { cookie: "aeion_session=%E0%A4%A" });
    expect(res.status).toBe(401);
  });
});

describe("Projects and the builder API", () => {
  test("slugs are unique per owner and ?version accepts a leading v", async () => {
    const u = await newUser("slugs");
    const a = await newProject(u, "Clearing Engine");
    const b = await newProject(u, "Clearing Engine");
    expect(a.slug).toBe("clearing-engine");
    expect(b.slug).toBe("clearing-engine-2");

    const spec = await call(`/api/v1/builder/projects/${b.slug}/spec?version=v0.1.0`, { bearer: u.builder });
    expect(spec.status).toBe(200);
    expect(spec.json.release.version).toBe("0.1.0");
  });

  test("a key stored for another purpose is never sent, and the failed project is rolled back", async () => {
    const u = await newUser("vault");
    const key = await call("/api/vault/keys", {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: { purpose: "llm_provider", provider: "openai", label: "LLM", secret: "sk-test-not-a-github-token-0000" },
    });
    expect(key.status).toBe(200);
    const res = await call("/api/projects", {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: {
        name: "Private Repo",
        sourceKind: "github_private",
        sourceRef: "https://github.com/example/private-repo",
        githubVaultKeyId: key.json.key.id,
      },
    });
    expect(res.status).toBe(400);
    expect(res.json.error).toContain("not a github_readonly key");
    const list = await call("/api/projects", { session: u.session });
    expect(list.json.projects).toHaveLength(0);
  });
});

describe("Model mixer defaults", () => {
  test("an OpenCode-only owner gets a cross-family mixer from that one key", () => {
    const mixer = buildDefaultMixer(["opencode-go"]);
    expect(mixer.elephant?.modelId).toBe("deepseek-v4.1-flash");
    expect(mixer.reviewer?.provider).toBe("opencode-go");
    expect(mixer.reviewer?.modelId).toBe("claude-haiku-5-5");
    expect(mixer.reviewer?.api).toBe("anthropic-messages");
    expect(inferVendorFamily("opencode-go", mixer.reviewer!.modelId)).not.toBe(
      inferVendorFamily("opencode-go", mixer.drafter!.modelId),
    );
  });

  test("without keys OpenAI drafts and current Claude reviews; every role is resolved", async () => {
    const mixer = buildDefaultMixer([]);
    expect(mixer.drafter?.provider).toBe("openai");
    expect(mixer.reviewer?.modelId).toBe("claude-sonnet-5-5");

    const u = await newUser("mixer");
    const p = await newProject(u, "Mixer Check");
    const cfg = await call(`/api/projects/${p.id}/mixer`, { session: u.session });
    expect(cfg.status).toBe(200);
    expect(Object.keys(cfg.json.effectiveAssignments)).toHaveLength(11);
    expect(cfg.json.crossFamilyEnforced).toBe(true);
  });

  test("OpenCode Go catalog lists enabled models, falls back when a model is disabled, and keeps the full APIError tail", () => {
    const ids = PROVIDER_CATALOG["opencode-go"].curatedModels.map((m) => m.id);
    expect(ids).toEqual([
      "deepseek-v4.1-flash",
      "claude-haiku-5-5",
      "glm-5.3-flash",
      "minimax-m3.1-flash",
      "qwen3.8-flash",
      "qwen4-max",
    ]);

    const enabled = ["deepseek-v4.1-flash", "glm-5.3-flash", "claude-haiku-5-5", "minimax-m3.1-flash"];
    expect(resolveEnabledOpenCodeModel("elephant", "glm-5.3-flash", enabled)).toBe("glm-5.3-flash");
    expect(resolveEnabledOpenCodeModel("elephant", "deepseek-v4-pro", enabled)).toBe("deepseek-v4.1-flash");
    expect(resolveEnabledOpenCodeModel("reviewer", "glm-5.3", enabled)).toBe("claude-haiku-5-5");

    const banner = "▗ flue run ▚ agent Elephant ▘ id 01M7KBBPTJE1AXNYW2TN3J635D db src/db.ts ".repeat(5);
    const tail =
      "OperationFailedError [FlueError]: direct(sub_1) failed: APIError: litellm.APIError: Model access is disabled.";
    const formatted = formatFlueFailure("elephant", 1, `${banner}\n${tail}`, "");
    expect(formatted).toContain("Model access is disabled.");
  });

  test("settled DEC answers appear inline in feature markdown and follow-up Goldfish prompts avoid looping", async () => {
    const promptRound1 = buildGoldfishPrompt({
      featureCode: "F-01",
      title: "Add login page",
      personaLabel: "Security & Trust",
      challengeFocus: "Trust boundaries",
      round: 0,
      isReassessment: false,
    });
    expect(promptRound1).toContain("Attack feature F-01");

    const promptFollowUp = buildGoldfishPrompt({
      featureCode: "F-01",
      title: "Add login page",
      personaLabel: "Security & Trust",
      challengeFocus: "Trust boundaries",
      round: 1,
      isReassessment: false,
    });
    expect(promptFollowUp).toContain("Follow-up verification (round 2)");
    expect(promptFollowUp).toContain("out of scope");

    const u = await newUser("resolve-batch");
    const p = await newProject(u, "Batch Resolve");
    const created = await call(`/api/projects/${p.id}/cards`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: { title: "Login page", summary: "Add login form calling existing endpoint.", writePaths: ["src/"] },
    });
    const cardId = created.json.card.id as string;
    const round1 = await call(`/api/projects/${p.id}/cards/${cardId}/interview`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: { message: "Add a login page for forum-web." },
    });
    expect(round1.json.card.goldfishSatisfied).toBe(false);
    const dec = round1.json.card.decisions[0];
    const r2 = await call(`/api/projects/${p.id}/cards/${cardId}/interview`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: {
        message: "Uniform 401/429 alert.",
        decisionAnswers: [{ decisionId: dec.id, answerText: "Uniform 401/429 alert with zero browser storage" }],
      },
    });
    const md = r2.json.card.draftMarkdown as string;
    expect(md).toContain("RESOLVED: Uniform 401/429 alert with zero browser storage");

    const openFindings = (r2.json.card.findings as Array<{ id: string; resolved: boolean }>).filter((f) => !f.resolved);
    const patched = await call(`/api/projects/${p.id}/cards/${cardId}`, {
      method: "PATCH",
      session: u.session,
      csrf: u.csrf,
      body: {
        writePaths: ["demo/forum-web/src/"],
        resolveFindingIds: openFindings.map((f) => ({ findingId: f.id, note: "Resolved in batch" })),
      },
    });
    expect(patched.status).toBe(200);
    expect(patched.json.card.writePaths).toEqual(["demo/forum-web/src/"]);
    expect(patched.json.card.goldfishSatisfied).toBe(true);
    const projectObj = {
      ...p,
      ownerId: "u",
      slug: p.slug,
      name: "Batch Resolve",
      description: "",
      sourceKind: "empty" as const,
      sourceRef: null,
      activeReleaseId: null,
      activeReleaseVersion: "0.1.0",
      activeReleaseTitle: "First",
      githubVaultKeyId: null,
      openshellSummary: null,
      createdAt: "",
      updatedAt: "",
    };
    const rebuiltMd = buildFeatureMarkdown({
      project: projectObj,
      release: { version: "0.1.0", title: "First" },
      card: patched.json.card,
      sequence: 1,
    });
    expect(rebuiltMd).toContain("demo/forum-web/src/");

    // Invalid or whitespace-only write_paths are refused cleanly with 400 on create and patch.
    for (const badPaths of [["/etc/passwd"], ["../outside"], ["src\\win"], ["   "]]) {
      const badCreate = await call(`/api/projects/${p.id}/cards`, {
        method: "POST",
        session: u.session,
        csrf: u.csrf,
        body: { title: "Bad scope", summary: "Invalid scope path must be refused.", writePaths: badPaths },
      });
      expect(badCreate.status).toBe(400);
      const badPatch = await call(`/api/projects/${p.id}/cards/${cardId}`, {
        method: "PATCH",
        session: u.session,
        csrf: u.csrf,
        body: { writePaths: badPaths },
      });
      expect(badPatch.status).toBe(400);
    }

    // Multiple long settled decisions stay compact within OBSERVABILITY_MAX_BYTES.
    const heavyCard: TableauCard = {
      ...patched.json.card,
      decisions: Array.from({ length: 6 }, (_, i) => ({
        id: `DEC-${100 + i}`,
        question: `How does boundary ${i} enforce invariants?`,
        rationale: "Boundary rationale",
        options: [],
        chosenOption: null,
        answerText: `${"Detailed policy answer *with asterisks* ".repeat(45)} #${i}`,
        blocking: true,
        resolved: true,
        raisedByPersona: "security" as const,
      })),
    };
    const heavyMd = buildFeatureMarkdown({
      project: projectObj,
      release: { version: "0.1.0", title: "First" },
      card: heavyCard,
      sequence: 1,
    });
    const validation = validateObservabilityMarkdown(heavyCard, heavyMd, "empty");
    expect(validation.byteCount).toBeLessThanOrEqual(12_000);
    expect(validation.valid).toBe(true);
    expect(validateObservabilityMarkdown({ ...heavyCard, writePaths: ["   "] }, heavyMd, "empty").writePathsValid).toBe(false);
  });
});

describe("Card lifecycle gates", () => {
  test("archived cards are read-only until restored to Idea", async () => {
    const u = await newUser("archive");
    const p = await newProject(u, "Archive Flow");
    const card = await call(`/api/projects/${p.id}/cards`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: { title: "Parked idea", summary: "A feature that is parked for a later release." },
    });
    const cardId = card.json.card.id as string;
    const move = (targetColumn: string) =>
      call(`/api/projects/${p.id}/cards/${cardId}/move`, {
        method: "POST",
        session: u.session,
        csrf: u.csrf,
        body: { targetColumn },
      });

    expect((await move("archived")).json.card.column).toBe("archived");
    const tableau = await call(`/api/projects/${p.id}/tableau`, { session: u.session });
    expect(tableau.json.cards).toHaveLength(0);
    expect(tableau.json.archivedCards).toHaveLength(1);

    const patch = await call(`/api/projects/${p.id}/cards/${cardId}`, {
      method: "PATCH",
      session: u.session,
      csrf: u.csrf,
      body: { title: "Edited while archived" },
    });
    expect(patch.status).toBe(409);
    expect((await move("goldfish_interview")).status).toBe(409);
    expect((await move("idea")).json.card.column).toBe("idea");
  });

  test("a direct review request is refused until the swarm and the owner are satisfied", async () => {
    const u = await newUser("review-gate");
    const p = await newProject(u, "Review Gate");
    const card = await call(`/api/projects/${p.id}/cards`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: { title: "Unapproved idea", summary: "A feature nobody has questioned or approved yet." },
    });
    const review = await call(`/api/projects/${p.id}/cards/${card.json.card.id}/review`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
    });
    expect(review.status).toBe(409);
    expect(String(review.json.error)).toContain("satisfied");

    const streamUnready = await call(`/api/projects/${p.id}/cards/${card.json.card.id}/review/stream`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
    });
    expect(streamUnready.status).toBe(409);
  });

  test("PATCH updates settled decision answers cleanly and review/stream emits progress to completion", async () => {
    const u = await newUser("stream-review");
    const p = await newProject(u, "Stream Review");
    const cardId = await satisfiedCard(u, p.id);

    const tab = await call(`/api/projects/${p.id}/tableau`, { session: u.session });
    const targetCard = tab.json.cards.find((c: TableauCard) => c.id === cardId) as TableauCard;
    const dec = targetCard.decisions[0]!;

    // Owner updates an already-settled DEC answer directly without re-running an interview round.
    const edited = await call(`/api/projects/${p.id}/cards/${cardId}`, {
      method: "PATCH",
      session: u.session,
      csrf: u.csrf,
      body: {
        decisionAnswers: [{ decisionId: dec.id, answerText: "Uniform 401/429 alert with zero browser storage" }],
      },
    });
    expect(edited.status).toBe(200);
    expect(edited.json.card.draftMarkdown).toContain("RESOLVED: Uniform 401/429 alert with zero browser storage");

    const streamRes = await app.handle(
      new Request(`http://127.0.0.1/api/projects/${p.id}/cards/${cardId}/review/stream`, {
        method: "POST",
        headers: { "x-aeion-session": u.session, "x-aeion": "1", "x-csrf-token": u.csrf },
      }),
    );
    expect(streamRes.status).toBe(200);
    expect(streamRes.headers.get("content-type")).toContain("text/event-stream");
    const bodyText = await streamRes.text();
    expect(bodyText).toContain("event: progress");
    expect(bodyText).toContain("event: complete");
    const completeLine = bodyText
      .split("\n\n")
      .find((f) => f.includes("event: complete"))
      ?.match(/^data:\s*(.+)$/m)?.[1];
    expect(completeLine).toBeDefined();
    const payload = JSON.parse(completeLine!) as { card: TableauCard };
    expect(payload.card.column).toBe("automated_review");
    expect(payload.card.reviewPassed).toBe(true);
  });

  test("PATCH refuses whitespace-only answers and unknown decision IDs without confirming assumptions", async () => {
    const u = await newUser("dec-guards");
    const p = await newProject(u, "Dec Guards");
    const card = await call(`/api/projects/${p.id}/cards`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: { title: "Guard decisions", summary: "Verify blank answerText and unknown decisionId fail closed." },
    });
    const cardId = card.json.card.id as string;
    const round1 = await call(`/api/projects/${p.id}/cards/${cardId}/interview`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: { message: "Initial pass to seed decisions and assumptions." },
    });
    expect(round1.status).toBe(200);
    const existingDecId = round1.json.card.decisions[0]!.id as string;

    const blank = await call(`/api/projects/${p.id}/cards/${cardId}`, {
      method: "PATCH",
      session: u.session,
      csrf: u.csrf,
      body: { decisionAnswers: [{ decisionId: existingDecId, answerText: "   \n\t  " }] },
    });
    expect(blank.status).toBe(422);

    const unknown = await call(`/api/projects/${p.id}/cards/${cardId}`, {
      method: "PATCH",
      session: u.session,
      csrf: u.csrf,
      body: { decisionAnswers: [{ decisionId: "DEC-DOES-NOT-EXIST", answerText: "Valid text" }] },
    });
    expect(unknown.status).toBe(400);

    const checkTab = await call(`/api/projects/${p.id}/tableau`, { session: u.session });
    const persisted = checkTab.json.cards.find((c: TableauCard) => c.id === cardId) as TableauCard;
    expect(persisted.decisions.find((d) => d.id === existingDecId)?.resolved).toBe(false);
  });

  test("cancelling an SSE review stream early never aborts or rolls back the completed review", async () => {
    const u = await newUser("sse-cancel");
    const p = await newProject(u, "SSE Cancel");
    const cardId = await satisfiedCard(u, p.id);

    const streamRes = await app.handle(
      new Request(`http://127.0.0.1/api/projects/${p.id}/cards/${cardId}/review/stream`, {
        method: "POST",
        headers: { "x-aeion-session": u.session, "x-aeion": "1", "x-csrf-token": u.csrf },
      }),
    );
    expect(streamRes.status).toBe(200);
    const reader = streamRes.body!.getReader();
    const firstChunk = await reader.read();
    expect(firstChunk.done).toBe(false);
    // Simulate client disconnect right after receiving the first progress frame.
    await reader.cancel();

    // Wait briefly for in-flight mock review to complete and save without tripping ERR_INVALID_STATE rollback.
    for (let i = 0; i < 40; i++) {
      const tab = await call(`/api/projects/${p.id}/tableau`, { session: u.session });
      const card = tab.json.cards.find((c: TableauCard) => c.id === cardId) as TableauCard;
      if (card.reviewPassed && card.column === "automated_review") {
        expect(card.latestReview?.verdict).toBe("approve");
        return;
      }
      await new Promise((r) => setTimeout(r, 50));
    }
    throw new Error("Expected cancelled SSE review to complete and persist in automated_review.");
  });

  test("forwardApiRequest enforces 413 body bounds for sized and chunked uploads and preserves Set-Cookie", async () => {
    const oversizedHeaderRes = await forwardApiRequest(
      new Request("http://127.0.0.1:4170/api/projects/p1/source/upload", {
        method: "POST",
        headers: { "content-length": String(106 * 1024 * 1024) },
      }),
      { targetOrigin: "http://127.0.0.1:1" },
    );
    expect(oversizedHeaderRes.status).toBe(413);

    const srv = Bun.serve({
      port: 0,
      async fetch(req) {
        await req.arrayBuffer().catch(() => null);
        const hdrs = new Headers({ "content-type": "application/json" });
        hdrs.append("set-cookie", "a=1; HttpOnly; Path=/");
        hdrs.append("set-cookie", "b=2; Path=/");
        return new Response(JSON.stringify({ ok: true }), { status: 200, headers: hdrs });
      },
    });
    try {
      const chunkedStream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new Uint8Array(64));
          controller.enqueue(new Uint8Array(64));
          controller.close();
        },
      });
      const oversizedChunkRes = await forwardApiRequest(
        new Request("http://127.0.0.1:4170/api/projects/p1/source/upload", {
          method: "POST",
          body: chunkedStream,
          duplex: "half",
        } as RequestInit & { duplex: "half" }),
        { targetOrigin: `http://127.0.0.1:${srv.port}`, maxBodyBytes: 100 },
      );
      expect(oversizedChunkRes.status).toBe(413);

      const okRes = await forwardApiRequest(new Request("http://127.0.0.1:4170/api/test"), {
        targetOrigin: `http://127.0.0.1:${srv.port}`,
      });
      expect(okRes.status).toBe(200);
      expect(okRes.headers.getSetCookie()).toEqual(["a=1; HttpOnly; Path=/", "b=2; Path=/"]);
      expect(await okRes.json()).toEqual({ ok: true });
    } finally {
      await srv.stop(true);
    }
  });

  test("changed content sends a reviewed or validated card back to the interview", () => {
    const card = { column: "validated", reviewPassed: true } as TableauCard;
    invalidateReview(card);
    expect(card.column).toBe("goldfish_interview");
    expect(card.reviewPassed).toBe(false);

    const idea = { column: "idea", reviewPassed: false } as TableauCard;
    invalidateReview(idea);
    expect(idea.column).toBe("idea");
  });

  test("a seal must move the version forward", async () => {
    const u = await newUser("seal");
    const p = await newProject(u, "Seal Order");
    const same = await call(`/api/projects/${p.id}/releases/validate`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: { nextReleaseTitle: "Again", nextReleaseVersion: "v0.1.0" },
    });
    expect(same.status).toBe(409);
    expect(same.json.error).toContain("must be greater");

    const forward = await call(`/api/projects/${p.id}/releases/validate`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: { nextReleaseTitle: "Next", nextReleaseVersion: "0.2.0" },
    });
    expect(forward.status).toBe(409);
    expect(forward.json.error).toContain("Validated column");
  });

  test("a write during a review is refused instead of being overwritten when the review saves", async () => {
    const u = await newUser("busy");
    const p = await newProject(u, "Busy Card");
    const cardId = await satisfiedCard(u, p.id);
    const base = `/api/projects/${p.id}/cards/${cardId}`;

    const review = call(`${base}/review`, { method: "POST", session: u.session, csrf: u.csrf });
    // The review awaits the Python validator; the withdrawal lands while it runs.
    await Bun.sleep(25);
    const withdraw = await call(`${base}/satisfy`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: { userSatisfied: false },
    });
    expect(withdraw.status).toBe(409);
    expect(withdraw.json.error).toContain("busy");
    expect((await review).status).toBe(200);

    // Once the review ended the same withdrawal goes through and demotes it.
    const after = await call(`${base}/satisfy`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: { userSatisfied: false },
    });
    expect(after.status).toBe(200);
    expect(after.json.card.userSatisfied).toBe(false);
    expect(after.json.card.reviewPassed).toBe(false);
  });

  test("two seals of one sheet: one wins, the other is refused and no second sheet opens", async () => {
    const u = await newUser("double-seal");
    const p = await newProject(u, "Double Seal");
    const cardId = await satisfiedCard(u, p.id);
    const base = `/api/projects/${p.id}/cards/${cardId}`;
    const reviewed = await call(`${base}/move`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: { targetColumn: "automated_review" },
    });
    expect(reviewed.json.card.reviewPassed).toBe(true);
    const validated = await call(`${base}/move`, {
      method: "POST",
      session: u.session,
      csrf: u.csrf,
      body: { targetColumn: "validated" },
    });
    expect(validated.status).toBe(200);

    const seal = (version: string) =>
      call(`/api/projects/${p.id}/releases/validate`, {
        method: "POST",
        session: u.session,
        csrf: u.csrf,
        body: { nextReleaseTitle: `Next ${version}`, nextReleaseVersion: version },
      });
    const sealing = [seal("0.2.0"), seal("0.3.0")];
    // A header rename racing the seal is refused too: the seal signs the header it read.
    const rename = call(`/api/projects/${p.id}/release`, {
      method: "PATCH",
      session: u.session,
      csrf: u.csrf,
      body: { title: "Renamed during seal", version: "0.7.0" },
    });
    const results = await Promise.all(sealing);
    expect(results.map((r) => r.status).sort()).toEqual([200, 409]);
    expect((await rename).status).toBe(409);

    const releases = await call(`/api/projects/${p.id}/releases`, { session: u.session });
    const rows = releases.json.releases as Array<{ id: string; status: string; version: string; title: string }>;
    expect(rows.filter((r) => r.status === "active")).toHaveLength(1);
    expect(rows.some((r) => r.title === "Renamed during seal")).toBe(false);

    // The store refuses a seal of a sheet that is no longer active, whatever the caller checked before.
    const ctx = StoreRepository.resolveSession(u.session)!;
    const sealedId = results.find((r) => r.status === 200)!.json.sealedRelease.id as string;
    expect(() =>
      StoreRepository.sealReleaseAndAdvance(ctx.db, {
        projectId: p.id,
        currentReleaseId: sealedId,
        bumpKind: "minor",
        riskScore: 0,
        sealedDigest: "x",
        approvalSignature: null,
        axiomSnapshotJson: {},
        observabilityManifestJson: {},
        cardsSnapshot: [],
        nextTitle: "Late",
        nextVersion: "0.9.0",
        cleanValidatedCards: true,
      }),
    ).toThrow(ReleaseNotActiveError);
  });
});

describe("Invite sandboxes", () => {
  test("ending an invite session erases its quarantined files from RAM", async () => {
    const inv = await call("/api/auth/invite", { method: "POST" });
    const session = inv.json.sessionToken as string;
    const csrf = inv.json.user.csrfToken as string;
    const p = await newProject({ session, csrf }, "Invite Upload");

    const tmp = mkdtempSync(join(tmpdir(), "aeion-invite-zip-"));
    try {
      const zipPath = join(tmp, "src.zip");
      const made = Bun.spawnSync([
        PYTHON_BIN,
        "-c",
        `import zipfile\nwith zipfile.ZipFile(${JSON.stringify(zipPath)}, "w") as z:\n    z.writestr("src/a.ts", "export const a = 1;\\n")\n`,
      ]);
      expect(made.exitCode).toBe(0);
      const form = new FormData();
      form.set("archive", new File([await Bun.file(zipPath).arrayBuffer()], "src.zip"));
      const upload = await app.handle(
        new Request(`http://127.0.0.1/api/projects/${p.id}/source/upload`, {
          method: "POST",
          headers: { "x-aeion-session": session, "x-aeion": "1", "x-csrf-token": csrf },
          body: form,
        }),
      );
      expect(upload.status).toBe(200);
      expect(listSandboxFiles(p.id)).toContain("src/a.ts");

      await call("/api/auth/logout", { method: "POST", session });
      expect(listSandboxFiles(p.id)).toHaveLength(0);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test("an import that ends after its invite session is not kept in RAM", async () => {
    const tmp = mkdtempSync(join(tmpdir(), "aeion-late-zip-"));
    try {
      const zipPath = join(tmp, "src.zip");
      const made = Bun.spawnSync([
        PYTHON_BIN,
        "-c",
        `import zipfile\nwith zipfile.ZipFile(${JSON.stringify(zipPath)}, "w") as z:\n    z.writestr("src/late.ts", "export const late = 1;\\n")\n`,
      ]);
      expect(made.exitCode).toBe(0);
      const before = inviteSandboxCount();
      // The owner session was torn down while the quarantine ran: no teardown is left to erase the snapshot.
      await expect(
        ingestUploadedArchive({
          projectId: `prj_late_${crypto.randomUUID()}`,
          sessionMode: "invite",
          ownerSessionId: "sess_already_torn_down",
          filename: "src.zip",
          archiveBytes: new Uint8Array(await Bun.file(zipPath).arrayBuffer()),
        }),
      ).rejects.toThrow("invite session ended");
      expect(inviteSandboxCount()).toBe(before);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });
});
