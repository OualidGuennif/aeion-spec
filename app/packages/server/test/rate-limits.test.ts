// Spec: knowledge/components/aeion-engine.md
// The bounds on pre-auth endpoints: per-client windows counted before the body is parsed, the request
// body policy, the invite cap, the login backoff, the hashing gate, the invite import gate, the invite
// upload body read and the kept-snapshot budget.

process.env.AEION_PERSISTENT_DB = ":memory:";
process.env.AEION_LLM = "mock";
process.env.AEION_SKIP_GITHUB_API = "1";

import { afterEach, beforeEach, describe, expect, setSystemTime, test } from "bun:test";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import type { OpenShellScanSummary } from "@aeion-spec/shared";
import { app } from "../src/app.ts";
import {
  clientKeyFor,
  clientLimits,
  ConcurrencyGate,
  FixedWindowLimiter,
  LoginBackoff,
  readTrustedProxyHops,
  resetAuthLimitsForTests,
  TooManyRequestsError,
  trustedProxyHopsNotice,
} from "../src/auth/limits.ts";
import { loginUser, UnauthorizedError } from "../src/auth/service.ts";
import { createInviteWorkspace, getInviteCount, MAX_ACTIVE_INVITES, StoreRepository } from "../src/db/repository.ts";
import { MAX_JSON_BODY_BYTES } from "../src/http/body-policy.ts";
import {
  clearInviteSandboxes,
  ingestGithubSource,
  INVITE_SNAPSHOT_BUDGET_BYTES,
  inviteSnapshotBytes,
  keepInviteSnapshot,
  listSandboxFiles,
  parseHelperResult,
  MAX_UPLOAD_FORM_PARTS,
  PayloadTooLargeError,
  readHelperOutput,
  readUploadFormWithin,
  RequestTimeoutError,
  runInviteImport,
  setInviteUploadDeadlineForTests,
  UnsupportedMediaTypeError,
} from "../src/openshell/service.ts";

const PYTHON_BIN = resolve(import.meta.dir, "../../../../.venv/bin/python");

let nowMs = 1_800_000_000_000;

beforeEach(() => {
  nowMs = 1_800_000_000_000;
  resetAuthLimitsForTests({ clock: () => nowMs, trustedProxyHops: 0 });
});

// Later test files in the same process start from empty windows, the real clock and the configured hops.
afterEach(() => {
  resetAuthLimitsForTests();
});

// app.handle has no socket peer, so every request here shares the "unknown" client key.
async function post(path: string, opts: { body?: unknown; session?: string } = {}) {
  const headers = new Headers();
  if (opts.body !== undefined) headers.set("content-type", "application/json");
  if (opts.session) headers.set("x-aeion-session", opts.session);
  const res = await app.handle(
    new Request(`http://localhost${path}`, {
      method: "POST",
      headers,
      body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
    }),
  );
  const json = (await res.json().catch(() => null)) as Record<string, any> | null;
  return { status: res.status, json, retryAfter: res.headers.get("retry-after") };
}

// A POST with a raw body, sent as JSON whatever it holds.
async function postRaw(path: string, body: string) {
  const res = await app.handle(
    new Request(`http://localhost${path}`, { method: "POST", headers: { "content-type": "application/json" }, body }),
  );
  return { status: res.status, retryAfter: res.headers.get("retry-after") };
}

async function registerViaApi(tag: string) {
  const email = `${tag}-${crypto.randomUUID()}@aeion.test`;
  const password = "strong-passphrase-2026!";
  const reg = await post("/api/auth/register", { body: { email, password, displayName: tag } });
  expect(reg.status).toBe(200);
  return { email, password };
}

// The settled outcome of one login, as an HTTP-like status.
async function loginStatus(email: string, password: string, clientKey: string): Promise<number> {
  try {
    await loginUser({ email, password }, clientKey);
    return 200;
  } catch (err) {
    if (err instanceof TooManyRequestsError) return 429;
    if (err instanceof UnauthorizedError) return 401;
    throw err;
  }
}

describe("Per-client limits on pre-auth endpoints", () => {
  test("a login burst from one client key is refused with Retry-After; another key is not", async () => {
    // Distinct emails, so the login backoff never triggers here.
    for (let i = 0; i < 10; i++) {
      const res = await post("/api/auth/login", { body: { email: `burst-${i}@aeion.test`, password: "wrong-passphrase-1" } });
      expect(res.status).toBe(401);
    }
    const refused = await post("/api/auth/login", { body: { email: "burst-x@aeion.test", password: "wrong-passphrase-1" } });
    expect(refused.status).toBe(429);
    expect(refused.retryAfter).toBe("60");

    // The window is per key: another client is still counted from zero.
    expect(() => clientLimits.login.hit("192.0.2.11")).not.toThrow();

    // Once the window elapses the first client is counted afresh.
    nowMs += 60_000;
    const again = await post("/api/auth/login", { body: { email: "burst-z@aeion.test", password: "wrong-passphrase-1" } });
    expect(again.status).toBe(401);
  });

  test("login requests with an unparsable or invalid body use the window; the next one is 429", async () => {
    for (let i = 0; i < 10; i++) {
      // A trailing slash reaches the same route and the same window.
      const path = i === 9 ? "/api/auth/login/" : "/api/auth/login";
      const res = i % 2 === 0 ? await postRaw(path, "{not json") : await post(path, { body: { email: 42 } });
      expect([400, 422]).toContain(res.status);
    }
    const refused = await post("/api/auth/login", { body: { email: "valid@aeion.test", password: "wrong-passphrase-1" } });
    expect(refused.status).toBe(429);
    expect(refused.retryAfter).toBe("60");
  });

  test("register requests with an unparsable or invalid body use the window; the next one is 429", async () => {
    for (let i = 0; i < 5; i++) {
      const res = i % 2 === 0 ? await postRaw("/api/auth/register", "{not json") : await post("/api/auth/register", { body: {} });
      expect([400, 422]).toContain(res.status);
    }
    const refused = await post("/api/auth/register", {
      body: { email: `late-${crypto.randomUUID()}@aeion.test`, password: "strong-passphrase-2026!", displayName: "late" },
    });
    expect(refused.status).toBe(429);
    expect(refused.retryAfter).toBe("900");
  });

  test("invite requests are still limited per client", async () => {
    const tokens: string[] = [];
    try {
      for (let i = 0; i < 5; i++) {
        const res = await post("/api/auth/invite");
        expect(res.status).toBe(200);
        tokens.push(res.json!.sessionToken);
      }
      const refused = await post("/api/auth/invite");
      expect(refused.status).toBe(429);
      expect(refused.retryAfter).toBe("600");
    } finally {
      for (const token of tokens) await post("/api/auth/logout", { session: token });
    }
  });

  test("forwarded addresses are ignored by default and from a peer that is not loopback", () => {
    const headers = new Headers({ "x-forwarded-for": "203.0.113.9, 192.0.2.1" });
    expect(clientKeyFor(headers, "127.0.0.1")).toBe("127.0.0.1");
    expect(clientKeyFor(headers, undefined)).toBe("unknown");
    resetAuthLimitsForTests({ clock: () => nowMs, trustedProxyHops: 1 });
    expect(clientKeyFor(headers, "198.51.100.7")).toBe("198.51.100.7");
    expect(clientKeyFor(headers, undefined)).toBe("unknown");
  });

  test("behind trusted hops and a loopback peer, the outermost trusted proxy's entry is the key", () => {
    resetAuthLimitsForTests({ clock: () => nowMs, trustedProxyHops: 1 });
    const headers = new Headers({ "x-forwarded-for": "203.0.113.9, 192.0.2.1" });
    for (const peer of ["127.0.0.1", "127.8.9.10", "::1", "::ffff:127.0.0.1"]) {
      expect(clientKeyFor(headers, peer)).toBe("192.0.2.1");
    }
    expect(clientKeyFor(new Headers(), "127.0.0.1")).toBe("127.0.0.1");
    expect(clientKeyFor(new Headers({ "x-forwarded-for": "a".repeat(5000) }), "127.0.0.1").length).toBe(200);

    resetAuthLimitsForTests({ clock: () => nowMs, trustedProxyHops: 2 });
    expect(clientKeyFor(headers, "127.0.0.1")).toBe("203.0.113.9");
    // A header shorter than the configured hops falls back to the peer.
    expect(clientKeyFor(new Headers({ "x-forwarded-for": "192.0.2.1" }), "127.0.0.1")).toBe("127.0.0.1");
  });

  test("AEION_TRUSTED_PROXY_HOPS accepts only a non-negative integer; anything else is 0", () => {
    expect(readTrustedProxyHops(undefined)).toBe(0);
    expect(readTrustedProxyHops("")).toBe(0);
    expect(readTrustedProxyHops("1")).toBe(1);
    expect(readTrustedProxyHops(" 2 ")).toBe(2);
    for (const bad of ["-1", "1.5", "abc", "1e3", "0x1", "99999999999999999999"]) {
      expect(readTrustedProxyHops(bad)).toBe(0);
    }
  });

  test("a hops value of 0 gives one startup warning line; an invalid one says it was ignored", () => {
    for (const unset of [undefined, "", "0"]) {
      const notice = trustedProxyHopsNotice(unset);
      expect(notice).toContain("AEION_TRUSTED_PROXY_HOPS is 0");
      expect(notice).toContain("share one bucket per endpoint");
      expect(notice).toContain("AEION_TRUSTED_PROXY_HOPS=1");
      expect(notice).not.toContain("\n");
    }
    for (const bad of ["abc", "-1"]) {
      const notice = trustedProxyHopsNotice(bad);
      expect(notice).toContain("ignored and treated as 0");
      expect(notice).toContain("share one bucket per endpoint");
      expect(notice).not.toContain("\n");
    }
    expect(trustedProxyHopsNotice("1")).toBeNull();
    expect(trustedProxyHopsNotice("2")).toBeNull();
  });

  test("the limiter and backoff key maps stay bounded under many distinct keys", () => {
    const limiter = new FixedWindowLimiter(1, 60_000, 100);
    for (let i = 0; i < 5_000; i++) limiter.hit(`key-${i}`);
    expect(limiter.size()).toBe(100);
    // The newest keys survive eviction: the last one is still counted.
    expect(() => limiter.hit("key-4999")).toThrow(TooManyRequestsError);
    // Expired windows are pruned before anything live is evicted.
    nowMs += 60_000;
    limiter.hit("fresh");
    expect(limiter.size()).toBe(1);

    const backoff = new LoginBackoff(100);
    for (let i = 0; i < 5_000; i++) backoff.finish(backoff.begin(`client-${i}`, "same@aeion.test"), "failure");
    expect(backoff.size()).toBe(100);

    // The shared limiters use the default cap of 10,000 keys.
    for (let i = 0; i < 10_050; i++) clientLimits.login.hit(`10.${i >> 16}.${(i >> 8) & 255}.${i & 255}`);
    expect(clientLimits.login.size()).toBe(10_000);
  });
});

describe("Global invite cap", () => {
  test("the invite past the cap is 429 and logging one out frees a slot", async () => {
    const tokens: string[] = [];
    try {
      // Filled below the route, so the per-client window stays out of this test.
      while (getInviteCount() < MAX_ACTIVE_INVITES) tokens.push(createInviteWorkspace().rawSessionToken);

      const refused = await post("/api/auth/invite");
      expect(refused.status).toBe(429);
      expect(refused.retryAfter).toBe("60");
      expect(refused.json!.error).toContain("Invite capacity reached");
      expect(getInviteCount()).toBe(MAX_ACTIVE_INVITES);

      await post("/api/auth/logout", { session: tokens.pop()! });
      const freed = await post("/api/auth/invite");
      expect(freed.status).toBe(200);
      tokens.push(freed.json!.sessionToken);
    } finally {
      for (const token of tokens) await post("/api/auth/logout", { session: token });
    }
  });
});

describe("Login backoff per client and email", () => {
  test("over HTTP: five failures lock even the right password until the window passes; success resets", async () => {
    const { email, password } = await registerViaApi("backoff");
    for (let i = 0; i < 5; i++) {
      const bad = await post("/api/auth/login", { body: { email, password: "wrong-passphrase-1" } });
      expect(bad.status).toBe(401);
    }
    // Locked before the password is checked: even the right one is refused.
    const locked = await post("/api/auth/login", { body: { email, password } });
    expect(locked.status).toBe(429);
    expect(locked.retryAfter).toBe("60");

    const otherEmail = await post("/api/auth/login", { body: { email: "someone-else@aeion.test", password: "wrong-passphrase-1" } });
    expect(otherEmail.status).toBe(401);

    nowMs += 60_000;
    expect((await post("/api/auth/login", { body: { email, password } })).status).toBe(200);
    // After a success, four failures do not lock: the count started again.
    for (let i = 0; i < 4; i++) {
      expect((await post("/api/auth/login", { body: { email, password: "wrong-passphrase-1" } })).status).toBe(401);
    }
    expect((await post("/api/auth/login", { body: { email, password } })).status).toBe(200);
  });

  test("one client's failures lock that client only; another signs in with the right password", async () => {
    const { email, password } = await registerViaApi("scoped");
    for (let i = 0; i < 5; i++) expect(await loginStatus(email, "wrong-passphrase-1", "client-a")).toBe(401);
    expect(await loginStatus(email, password, "client-a")).toBe(429);
    expect(await loginStatus(email, password, "client-b")).toBe(200);
  });

  test("ten concurrent wrong passwords from one client: at most five are checked, and the lock is not extended", async () => {
    const { email, password } = await registerViaApi("burst");
    const statuses = await Promise.all(
      Array.from({ length: 10 }, () => loginStatus(email, "wrong-passphrase-1", "client-c")),
    );
    const unauthorized = statuses.filter((s) => s === 401).length;
    expect(unauthorized).toBeLessThanOrEqual(5);
    expect(statuses.filter((s) => s === 429).length).toBe(10 - unauthorized);
    // The lock is the first one: 60 s left, and open again once they pass.
    let retryAfterSeconds = 0;
    try {
      await loginUser({ email, password }, "client-c");
    } catch (err) {
      expect(err).toBeInstanceOf(TooManyRequestsError);
      retryAfterSeconds = (err as TooManyRequestsError).retryAfterSeconds;
    }
    expect(retryAfterSeconds).toBe(60);
    nowMs += 60_000;
    expect(await loginStatus(email, password, "client-c")).toBe(200);
  });

  test("the lock doubles up to 15 minutes, for unknown emails too, and ignores case and spaces", () => {
    const backoff = new LoginBackoff();
    const email = "nobody@aeion.test";
    const fail = () => backoff.finish(backoff.begin("client", email), "failure");
    // A probe reserves and releases without counting.
    const retryAfter = (client = "client") => {
      try {
        backoff.finish(backoff.begin(client, ` ${email.toUpperCase()} `), "error");
        return 0;
      } catch (err) {
        return (err as TooManyRequestsError).retryAfterSeconds;
      }
    };
    for (let i = 0; i < 5; i++) fail();
    expect(retryAfter()).toBe(60);
    expect(retryAfter("other-client")).toBe(0);
    // Each failure right after a lock ends doubles the next lock.
    let lockSeconds = 60;
    for (const seconds of [120, 240, 480, 900, 900]) {
      nowMs += lockSeconds * 1000;
      expect(retryAfter()).toBe(0);
      fail();
      expect(retryAfter()).toBe(seconds);
      lockSeconds = seconds;
    }
    nowMs += lockSeconds * 1000;
    backoff.finish(backoff.begin("client", email), "success");
    expect(retryAfter()).toBe(0);
    expect(backoff.size()).toBe(0);

    // A record idle for 15 minutes past its lock is forgotten: one failure no longer locks.
    for (let i = 0; i < 5; i++) fail();
    nowMs += 60_000 + 15 * 60_000;
    fail();
    expect(retryAfter()).toBe(0);
  });

  test("attempts in flight count against those left; errors release without counting", () => {
    const backoff = new LoginBackoff();
    const held = Array.from({ length: 5 }, () => backoff.begin("client", "a@aeion.test"));
    expect(() => backoff.begin("client", "a@aeion.test")).toThrow(TooManyRequestsError);
    for (const attempt of held) backoff.finish(attempt, "error");
    // Settling twice changes nothing.
    backoff.finish(held[0]!, "failure");
    expect(backoff.size()).toBe(0);

    // After a lock expires only one attempt may run at a time.
    for (let i = 0; i < 5; i++) backoff.finish(backoff.begin("client", "a@aeion.test"), "failure");
    nowMs += 60_000;
    const one = backoff.begin("client", "a@aeion.test");
    expect(() => backoff.begin("client", "a@aeion.test")).toThrow(TooManyRequestsError);
    backoff.finish(one, "error");
    expect(() => backoff.finish(backoff.begin("client", "a@aeion.test"), "error")).not.toThrow();
  });
});

describe("Password hashing concurrency gate", () => {
  test("never runs more than four at once and refuses past a queue of 32", async () => {
    const gate = new ConcurrencyGate(4, 32);
    let active = 0;
    let peak = 0;
    const pending: Array<() => void> = [];
    const task = () =>
      new Promise<void>((resolve) => {
        active += 1;
        peak = Math.max(peak, active);
        pending.push(() => {
          active -= 1;
          resolve();
        });
      });
    const runs = Array.from({ length: 36 }, () => gate.run(task));
    await Bun.sleep(0);
    expect(active).toBe(4);
    await expect(gate.run(task)).rejects.toBeInstanceOf(TooManyRequestsError);

    // Finish tasks one at a time; each freed slot goes to the next waiter.
    while (pending.length > 0) {
      pending.shift()!();
      await Bun.sleep(0);
    }
    await Promise.all(runs);
    expect(peak).toBe(4);
    expect(active).toBe(0);
  });

  test("a throwing task releases its slot", async () => {
    // One slot and no queue: a leaked slot would turn the next run into a 429.
    const gate = new ConcurrencyGate(1, 0);
    await expect(gate.run(async () => {
      throw new Error("hash failed");
    })).rejects.toThrow("hash failed");
    expect(await gate.run(async () => "ok")).toBe("ok");
  });
});

// A promise the test settles by hand, standing in for an import's helper.
function held<T = void>() {
  let release!: (value: T) => void;
  let fail!: (err: Error) => void;
  const promise = new Promise<T>((res, rej) => {
    release = res;
    fail = rej;
  });
  return { promise, release, fail };
}

describe("Invite import gate", () => {
  test("while one import runs, a second from the same session is refused at once", async () => {
    const first = held();
    const running = runInviteImport("sess_gate_same", () => first.promise);
    let secondRan = false;
    await expect(
      runInviteImport("sess_gate_same", async () => {
        secondRan = true;
      }),
    ).rejects.toBeInstanceOf(TooManyRequestsError);
    expect(secondRan).toBe(false);
    // A GitHub import of that session takes the same gate: refused before any helper runs.
    await expect(
      ingestGithubSource({
        projectId: "proj_gate_same",
        sessionMode: "invite",
        ownerSessionId: "sess_gate_same",
        sourceKind: "github_public",
        repoUrl: "https://github.com/example/example",
      }),
    ).rejects.toBeInstanceOf(TooManyRequestsError);
    first.release();
    await running;
    expect(await runInviteImport("sess_gate_same", async () => "again")).toBe("again");
  });

  test("imports from other sessions run one at a time, four wait, and the next is refused", async () => {
    const holds = Array.from({ length: 5 }, () => held());
    const started: number[] = [];
    const runs = holds.map((hold, i) =>
      runInviteImport(`sess_gate_queue_${i}`, async () => {
        started.push(i);
        await hold.promise;
        return i;
      }),
    );
    await Bun.sleep(0);
    expect(started).toEqual([0]);
    await expect(runInviteImport("sess_gate_queue_5", async () => 5)).rejects.toBeInstanceOf(TooManyRequestsError);

    // Each finished import hands its slot to the next waiter, never two at once.
    for (let i = 0; i < 5; i++) {
      holds[i]!.release();
      await Bun.sleep(0);
      expect(started).toEqual(Array.from({ length: Math.min(i + 2, 5) }, (_, k) => k));
    }
    expect(await Promise.all(runs)).toEqual([0, 1, 2, 3, 4]);
    // The refused session was never marked: it may import now.
    expect(await runInviteImport("sess_gate_queue_5", async () => 5)).toBe(5);
  });

  test("a throwing task releases both the slot and the session mark", async () => {
    await expect(
      runInviteImport("sess_gate_throw", async () => {
        throw new Error("helper failed");
      }),
    ).rejects.toThrow("helper failed");
    await expect(
      runInviteImport("sess_gate_throw", () => {
        throw new Error("failed before any await");
      }),
    ).rejects.toThrow("failed before any await");
    const failing = held();
    const run = runInviteImport("sess_gate_throw", () => failing.promise);
    failing.fail(new Error("failed while held"));
    await expect(run).rejects.toThrow("failed while held");

    // A leaked slot would leave this import waiting instead of running at once.
    let ran = false;
    const next = runInviteImport("sess_gate_throw", async () => {
      ran = true;
    });
    await Bun.sleep(0);
    expect(ran).toBe(true);
    await next;
  });
});

describe("Invite snapshot budget at keep time", () => {
  // One shared 1 MiB string: counted once per file, stored once.
  const mib = "x".repeat(1024 * 1024);
  const filesOf = (count: number, prefix = "f") =>
    Object.fromEntries(Array.from({ length: count }, (_, i) => [`${prefix}${i}.txt`, mib]));
  const entryFor = (owner: string, files: Record<string, string>, utf16Text = false) => ({
    sessionMode: "invite" as const,
    ownerSessionId: owner,
    files,
    summary: {} as OpenShellScanSummary,
    utf16Text,
  });

  // Keeps 270 MiB for one project and fills the budget with another, leaving less than 1 MiB free.
  function nearlyFull(tag: string) {
    const owner = `inv_sess_${tag}_${crypto.randomUUID()}`;
    keepInviteSnapshot(`proj_${tag}_p`, entryFor(owner, filesOf(270)));
    const free = INVITE_SNAPSHOT_BUDGET_BYTES - inviteSnapshotBytes();
    // "g0.txt" and the like add at most 9 bytes of path per file.
    keepInviteSnapshot(`proj_${tag}_fill`, entryFor(owner, filesOf(Math.floor((free - 4096) / (1024 * 1024 + 9)), "g")));
    expect(INVITE_SNAPSHOT_BUDGET_BYTES - inviteSnapshotBytes()).toBeLessThan(1024 * 1024 + 4096 + 16 * 1024);
    return owner;
  }

  test("a replacement by a smaller snapshot is kept when the budget is nearly full", () => {
    const usedBase = inviteSnapshotBytes();
    const owner = nearlyFull("smaller");
    try {
      const before = inviteSnapshotBytes();
      keepInviteSnapshot("proj_smaller_p", entryFor(owner, filesOf(269)));
      expect(listSandboxFiles("proj_smaller_p")).toHaveLength(269);
      expect(inviteSnapshotBytes()).toBe(before - (1024 * 1024 + "f269.txt".length));
    } finally {
      clearInviteSandboxes(owner);
    }
    expect(inviteSnapshotBytes()).toBe(usedBase);
  });

  test("a result past the budget net of the replaced snapshot is refused; the previous one and its bytes stay", () => {
    const usedBase = inviteSnapshotBytes();
    const owner = nearlyFull("over");
    try {
      const before = inviteSnapshotBytes();
      expect(() => keepInviteSnapshot("proj_over_p", entryFor(owner, filesOf(272)))).toThrow(TooManyRequestsError);
      expect(inviteSnapshotBytes()).toBe(before);
      expect(listSandboxFiles("proj_over_p")).toHaveLength(270);
      // A new project past the budget is refused the same way.
      expect(() => keepInviteSnapshot("proj_over_q", entryFor(owner, filesOf(2)))).toThrow(TooManyRequestsError);
      expect(listSandboxFiles("proj_over_q")).toEqual([]);
    } finally {
      clearInviteSandboxes(owner);
    }
    expect(inviteSnapshotBytes()).toBe(usedBase);
  });

  test("kept paths and contents count at their in-memory size, not their UTF-8 size", () => {
    const usedBase = inviteSnapshotBytes();
    const owner = `inv_sess_width_${crypto.randomUUID()}`;
    const keptBytes = (files: Record<string, string>, utf16Text = false) => {
      keepInviteSnapshot("proj_width", entryFor(owner, files, utf16Text));
      return inviteSnapshotBytes() - usedBase;
    };
    try {
      // From a result whose text was ASCII only, each string counts on its own. ASCII: 1 byte per character.
      expect(keptBytes({ "a.txt": "x".repeat(100) })).toBe(5 + 100);
      // Latin-1 accents stay 1 byte per character, though each is 2 bytes of UTF-8.
      expect(keptBytes({ "é.txt": "é".repeat(100) })).toBe(5 + 100);
      // One character above U+00FF makes the whole string 2 bytes per code unit.
      expect(keptBytes({ "a.txt": `${"x".repeat(99)}€` })).toBe(5 + 2 * 100);
      // An astral character is two code units; a wide path counts on its own.
      expect(keptBytes({ "€.txt": `${"x".repeat(98)}😀` })).toBe(2 * 5 + 2 * 100);
      // From a result decoded as UTF-16, every string counts 2 bytes per code unit, ASCII ones included.
      expect(keptBytes({ "a.txt": "x".repeat(100), "b.txt": "é" }, true)).toBe(2 * (5 + 100) + 2 * (5 + 1));
    } finally {
      clearInviteSandboxes(owner);
    }
    expect(inviteSnapshotBytes()).toBe(usedBase);
  });

  test("replacement, logout and expiry release the kept bytes", async () => {
    const usedBase = inviteSnapshotBytes();
    // Path bytes count too: "a.txt" is 5 bytes, so this entry is 100.
    const owner = `inv_sess_release_${crypto.randomUUID()}`;
    keepInviteSnapshot("proj_release_a", entryFor(owner, { "a.txt": "x".repeat(95) }));
    expect(inviteSnapshotBytes()).toBe(usedBase + 100);
    keepInviteSnapshot("proj_release_a", entryFor(owner, { "a.txt": "€".repeat(72) + "x" }));
    expect(inviteSnapshotBytes()).toBe(usedBase + 5 + 2 * 73);
    clearInviteSandboxes(owner);
    expect(inviteSnapshotBytes()).toBe(usedBase);

    // Logout of a live invite session.
    const loggedOut = await post("/api/auth/invite");
    const token = loggedOut.json!.sessionToken as string;
    const sessionId = StoreRepository.resolveSession(token)!.session.id;
    keepInviteSnapshot("proj_release_logout", entryFor(sessionId, { "a.txt": "x".repeat(95) }));
    expect(inviteSnapshotBytes()).toBe(usedBase + 100);
    await post("/api/auth/logout", { session: token });
    expect(inviteSnapshotBytes()).toBe(usedBase);
    expect(listSandboxFiles("proj_release_logout")).toEqual([]);

    // Expiry of another, past its two-hour lifetime.
    const expiring = createInviteWorkspace();
    keepInviteSnapshot("proj_release_expiry", entryFor(expiring.session.id, { "a.txt": "x".repeat(95) }));
    const beforeExpiry = inviteSnapshotBytes();
    expect(beforeExpiry).toBe(usedBase + 100);
    try {
      setSystemTime(new Date(Date.now() + 3 * 60 * 60 * 1000));
      getInviteCount();
    } finally {
      setSystemTime();
    }
    // Invites left by earlier test files expire too, so their snapshots may go with this one.
    expect(inviteSnapshotBytes()).toBeLessThanOrEqual(beforeExpiry - 100);
    expect(listSandboxFiles("proj_release_expiry")).toEqual([]);
  });
});

// A one-file zip, written by Python so the test needs no zip library.
function writeZip(dir: string, files: Record<string, string> = { "src/a.ts": "export const a = 1;\n" }): string {
  const zipPath = join(dir, "src.zip");
  const made = Bun.spawnSync([
    PYTHON_BIN,
    "-c",
    'import json, sys, zipfile\nwith zipfile.ZipFile(sys.argv[1], "w") as z:\n    for name, text in json.loads(sys.argv[2]).items():\n        z.writestr(name, text)\n',
    zipPath,
    JSON.stringify(files),
  ]);
  expect(made.exitCode).toBe(0);
  return zipPath;
}

// A browser-style boundary, and a stored (uncompressed) zip whose file holds it mid-line, followed by
// bytes no delimiter has: content the form parser leaves in the part, which the part cap must not count.
const BOUNDARY_IN_ZIP = "----AeionFormBoundary7MA4YWxkTrZu0gW";
function zipHoldingBoundary(dir: string, boundary = BOUNDARY_IN_ZIP): Uint8Array<ArrayBuffer> {
  const text = ["x", "-x", ".", "=", "/"].map((after) => `see --${boundary}${after} here;`).join(" ");
  return new Uint8Array(readFileSync(writeZip(dir, { "src/a.ts": `// ${text.repeat(3)}\nexport const a = 1;\n` })));
}

// A multipart body of one part, `archive`, holding `zip` as is.
function archiveBody(boundary: string, zip: Uint8Array): Uint8Array<ArrayBuffer> {
  return new Uint8Array(
    Buffer.concat([
      Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name="archive"; filename="src.zip"\r\nContent-Type: application/zip\r\n\r\n`),
      zip,
      Buffer.from(`\r\n--${boundary}--\r\n`),
    ]),
  );
}

function occurrences(bytes: Uint8Array, text: string): number {
  const haystack = Buffer.from(bytes);
  let count = 0;
  for (let at = haystack.indexOf(text); at !== -1; at = haystack.indexOf(text, at + 1)) count += 1;
  return count;
}

describe("Invite upload route", () => {
  type InviteUser = { session: string; csrf: string };
  async function send(
    path: string,
    u: InviteUser,
    init: { method?: string; body?: BodyInit; json?: unknown; contentType?: string } = {},
  ) {
    const headers = new Headers({ "x-aeion-session": u.session, "x-aeion": "1", "x-csrf-token": u.csrf });
    if (init.json !== undefined) headers.set("content-type", "application/json");
    if (init.contentType) headers.set("content-type", init.contentType);
    const res = await app.handle(
      new Request(`http://127.0.0.1${path}`, {
        method: init.method ?? "GET",
        headers,
        body: init.json !== undefined ? JSON.stringify(init.json) : init.body,
      }),
    );
    return { status: res.status, json: (await res.json().catch(() => null)) as Record<string, any> | null };
  }

  async function inviteUser(): Promise<InviteUser> {
    const inv = await post("/api/auth/invite");
    return { session: inv.json!.sessionToken as string, csrf: inv.json!.user.csrfToken as string };
  }

  async function createProject(u: InviteUser, name: string): Promise<string> {
    const created = await send("/api/projects", u, {
      method: "POST",
      json: { name, sourceKind: "empty", releaseVersion: "0.1.0" },
    });
    expect(created.status).toBe(200);
    return created.json!.project.id as string;
  }

  async function archiveForm(zipPath: string): Promise<FormData> {
    const form = new FormData();
    form.set("archive", new File([await Bun.file(zipPath).arrayBuffer()], "src.zip"));
    return form;
  }

  test("a request that fails before a result is kept leaves the previous snapshot and summary unchanged", async () => {
    const u = await inviteUser();
    const tmp = mkdtempSync(join(tmpdir(), "aeion-gate-zip-"));
    try {
      const projectId = await createProject(u, "Gate Upload");
      const zipPath = writeZip(tmp);
      const upload = (form: FormData) => send(`/api/projects/${projectId}/source/upload`, u, { method: "POST", body: form });
      const validForm = () => archiveForm(zipPath);

      expect((await upload(await validForm())).status).toBe(200);
      const kept = await send(`/api/projects/${projectId}/source/files`, u);
      expect(kept.json!.files).toEqual(["src/a.ts"]);
      const keptBytes = inviteSnapshotBytes();

      // No archive field: refused before any helper runs.
      const missing = new FormData();
      missing.set("other", "x");
      expect((await upload(missing)).status).toBe(400);
      // Not multipart: refused before the body is read.
      const urlencoded = await send(`/api/projects/${projectId}/source/upload`, u, {
        method: "POST",
        body: new URLSearchParams({ archive: "x" }),
      });
      expect(urlencoded.status).toBe(415);
      expect(urlencoded.json!.error).toBe("Upload must be multipart/form-data.");
      // Not an archive: the helper fails.
      const broken = new FormData();
      broken.set("archive", new File([new TextEncoder().encode("not an archive")], "src.zip"));
      const failed = await upload(broken);
      expect(failed.status).toBeGreaterThanOrEqual(400);

      const after = await send(`/api/projects/${projectId}/source/files`, u);
      expect(after.json!.files).toEqual(["src/a.ts"]);
      expect(after.json!.openshellSummary).toEqual(kept.json!.openshellSummary);
      expect(inviteSnapshotBytes()).toBe(keptBytes);

      // The failures released the gate and the session mark: the next upload runs.
      expect((await upload(await validForm())).status).toBe(200);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
      await post("/api/auth/logout", { session: u.session });
    }
  }, 60_000);

  test("an archive whose bytes hold the request's boundary uploads like any other", async () => {
    const u = await inviteUser();
    const tmp = mkdtempSync(join(tmpdir(), "aeion-boundary-route-"));
    try {
      const projectId = await createProject(u, "Boundary Upload");
      const zip = zipHoldingBoundary(tmp);
      // More boundaries than the cap allows delimiters: counting them all refused this upload (400).
      expect(occurrences(zip, `--${BOUNDARY_IN_ZIP}`)).toBeGreaterThan(MAX_UPLOAD_FORM_PARTS + 1);
      const res = await send(`/api/projects/${projectId}/source/upload`, u, {
        method: "POST",
        body: archiveBody(BOUNDARY_IN_ZIP, zip),
        contentType: `multipart/form-data; boundary=${BOUNDARY_IN_ZIP}`,
      });
      expect(res.status).toBe(200);
      expect((await send(`/api/projects/${projectId}/source/files`, u)).json!.files).toEqual(["src/a.ts"]);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
      await post("/api/auth/logout", { session: u.session });
    }
  }, 60_000);

  test("a signed-in upload reads its body through the same caps: one archive is kept, too many parts are a 400", async () => {
    const reg = await post("/api/auth/register", {
      body: { email: `upload-${crypto.randomUUID()}@aeion.test`, password: "strong-passphrase-2026!", displayName: "upload" },
    });
    expect(reg.status).toBe(200);
    const u = { session: reg.json!.sessionToken as string, csrf: reg.json!.user.csrfToken as string };
    const tmp = mkdtempSync(join(tmpdir(), "aeion-auth-zip-"));
    try {
      const projectId = await createProject(u, "Signed-in Upload");
      const zipPath = writeZip(tmp);
      const upload = (form: FormData) => send(`/api/projects/${projectId}/source/upload`, u, { method: "POST", body: form });
      expect((await upload(await archiveForm(zipPath))).status).toBe(200);
      const kept = await send(`/api/projects/${projectId}/source/files`, u);
      expect(kept.json!.files).toEqual(["src/a.ts"]);

      const crowded = await archiveForm(zipPath);
      for (let i = 0; i < MAX_UPLOAD_FORM_PARTS; i++) crowded.append(`extra${i}`, "x");
      const refused = await upload(crowded);
      expect(refused.status).toBe(400);
      expect(refused.json!.error).toBe("Upload form has too many fields; nothing was kept.");
      const after = await send(`/api/projects/${projectId}/source/files`, u);
      expect(after.json!.openshellSummary).toEqual(kept.json!.openshellSummary);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
      await post("/api/auth/logout", { session: u.session });
    }
  }, 60_000);

  test("a result with one non-ASCII character counts every kept string at 2 bytes per code unit", async () => {
    const u = await inviteUser();
    const tmp = mkdtempSync(join(tmpdir(), "aeion-width-zip-"));
    try {
      const projectId = await createProject(u, "Mixed Text Upload");
      const files = { "src/a.ts": "export const a = 1;\n".repeat(50), "docs/b.md": "café\n" };
      const zipPath = writeZip(tmp, files);
      const usedBase = inviteSnapshotBytes();
      expect((await send(`/api/projects/${projectId}/source/upload`, u, { method: "POST", body: await archiveForm(zipPath) })).status).toBe(200);
      expect((await send(`/api/projects/${projectId}/source/files`, u)).json!.files).toEqual(["docs/b.md", "src/a.ts"]);
      // The helper's output held "é", so it was decoded as UTF-16: the ASCII file counts double too.
      const codeUnits = Object.entries(files).reduce((sum, [path, text]) => sum + path.length + text.length, 0);
      expect(inviteSnapshotBytes() - usedBase).toBe(2 * codeUnits);
    } finally {
      rmSync(tmp, { recursive: true, force: true });
      await post("/api/auth/logout", { session: u.session });
    }
  }, 60_000);

  // The route's 120 s deadline is shortened through its one setting; the gate and the helper stay real.
  test("a body that never finishes is a 408 at its deadline, keeps nothing and lets the queued import run", async () => {
    const DEADLINE_MS = 300;
    setInviteUploadDeadlineForTests(DEADLINE_MS);
    const a = await inviteUser();
    const b = await inviteUser();
    const tmp = mkdtempSync(join(tmpdir(), "aeion-stall-zip-"));
    try {
      const projectA = await createProject(a, "Stalled Upload");
      const projectB = await createProject(b, "Queued Upload");
      const zipPath = writeZip(tmp);
      const usedBase = inviteSnapshotBytes();
      expect((await send(`/api/projects/${projectA}/source/upload`, a, { method: "POST", body: await archiveForm(zipPath) })).status).toBe(200);
      const kept = await send(`/api/projects/${projectA}/source/files`, a);
      const oneSnapshot = inviteSnapshotBytes() - usedBase;
      expect(oneSnapshot).toBeGreaterThan(0);

      // A body that starts, then never sends another byte nor ends.
      let cancelled = false;
      const stalled = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new TextEncoder().encode('--zz\r\nContent-Disposition: form-data; name="archive"; filename="src.zip"\r\n\r\nPK'));
        },
        cancel() {
          cancelled = true;
        },
      });
      const finished: string[] = [];
      const startedAt = performance.now();
      const stalledRun = send(`/api/projects/${projectA}/source/upload`, a, {
        method: "POST",
        body: stalled,
        contentType: "multipart/form-data; boundary=zz",
      }).then((res) => {
        finished.push("stalled");
        return res;
      });
      // Let the stalled upload take the one slot before the next one queues behind it.
      await Bun.sleep(50);
      const queuedRun = send(`/api/projects/${projectB}/source/upload`, b, { method: "POST", body: await archiveForm(zipPath) }).then(
        (res) => {
          finished.push("queued");
          return res;
        },
      );

      const stalledRes = await stalledRun;
      expect(stalledRes.status).toBe(408);
      expect(stalledRes.json!.error).toContain("did not finish within 0.3 s; nothing was kept");
      expect(performance.now() - startedAt).toBeGreaterThanOrEqual(DEADLINE_MS - 5);
      expect(cancelled).toBe(true);

      // The queued import ran only once the stalled one let go of the slot.
      expect((await queuedRun).status).toBe(200);
      expect(finished).toEqual(["stalled", "queued"]);

      // The stalled upload kept nothing: A's snapshot and summary are as they were, and the budget holds
      // exactly A's snapshot and B's identical one.
      const after = await send(`/api/projects/${projectA}/source/files`, a);
      expect(after.json!.files).toEqual(["src/a.ts"]);
      expect(after.json!.openshellSummary).toEqual(kept.json!.openshellSummary);
      expect(inviteSnapshotBytes()).toBe(usedBase + 2 * oneSnapshot);

      // The stalled session's mark is gone: its next upload runs.
      expect((await send(`/api/projects/${projectA}/source/upload`, a, { method: "POST", body: await archiveForm(zipPath) })).status).toBe(200);
    } finally {
      setInviteUploadDeadlineForTests();
      rmSync(tmp, { recursive: true, force: true });
      await post("/api/auth/logout", { session: a.session });
      await post("/api/auth/logout", { session: b.session });
    }
  }, 60_000);
});

describe("Bounded upload body read", () => {
  const MIB = 1024 * 1024;
  const requestOf = (body: ReadableStream<Uint8Array> | FormData | string, contentType?: string) =>
    new Request("http://127.0.0.1/upload", {
      method: "POST",
      body,
      ...(contentType ? { headers: { "content-type": contentType } } : {}),
    });

  test("a body that never ends is cancelled at the deadline and is a 408", async () => {
    let cancelled = false;
    const endless = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode("--zz\r\n"));
      },
      cancel() {
        cancelled = true;
      },
    });
    const startedAt = performance.now();
    const read = readUploadFormWithin(requestOf(endless, "multipart/form-data; boundary=zz"), 100);
    await expect(read).rejects.toBeInstanceOf(RequestTimeoutError);
    await expect(read).rejects.toMatchObject({ status: 408 });
    expect(performance.now() - startedAt).toBeGreaterThanOrEqual(95);
    expect(cancelled).toBe(true);
  });

  test("a body that ends in time parses as before", async () => {
    const form = new FormData();
    form.set("archive", new File([new Uint8Array(4096).fill(7)], "src.zip"));
    form.set("note", "kept");
    const parsed = await readUploadFormWithin(requestOf(form), 5_000);
    const file = parsed.get("archive") as File;
    expect(file.name).toBe("src.zip");
    expect(new Uint8Array(await file.arrayBuffer())).toEqual(new Uint8Array(4096).fill(7));
    expect(parsed.get("note")).toBe("kept");
  });

  test("a body past the cap is cancelled and is a 413, the server's 106 MiB cap by default", async () => {
    let cancelled = false;
    let sent = 0;
    // An endless producer: only the cap ends the read.
    const endless = new ReadableStream<Uint8Array>({
      pull(controller) {
        sent += MIB;
        controller.enqueue(new Uint8Array(MIB));
      },
      cancel() {
        cancelled = true;
      },
    });
    const read = readUploadFormWithin(requestOf(endless, "multipart/form-data; boundary=zz"), 30_000);
    await expect(read).rejects.toBeInstanceOf(PayloadTooLargeError);
    await expect(read).rejects.toThrow("106 MiB");
    expect(cancelled).toBe(true);
    // The read stopped at the first chunk past the cap, give or take what the stream had queued.
    expect(sent).toBeLessThanOrEqual(110 * MIB);
  });

  // A multipart body of `parts` tiny fields.
  const multipartOf = (boundary: string, parts: number) =>
    Array.from({ length: parts }, (_, i) => `--${boundary}\r\nContent-Disposition: form-data; name="f${i}"\r\n\r\nv${i}\r\n`).join("") +
    `--${boundary}--\r\n`;

  // A body source that records whether it was read or cancelled; it is read only when asked.
  function trackedSource(chunks: (string | Uint8Array)[], delayMs = 0) {
    const state = { pulls: 0, cancelled: false };
    const queue = chunks.map((chunk) => (typeof chunk === "string" ? new TextEncoder().encode(chunk) : chunk));
    const stream = new ReadableStream<Uint8Array>(
      {
        async pull(controller) {
          state.pulls += 1;
          if (delayMs) await Bun.sleep(delayMs);
          const next = queue.shift();
          if (next) controller.enqueue(next);
          else controller.close();
        },
        cancel() {
          state.cancelled = true;
        },
      },
      { highWaterMark: 0 },
    );
    return { stream, state };
  }

  test("anything but multipart/form-data with a valid boundary is a 415, cancelled before any read", async () => {
    const refusedTypes = [
      "application/x-www-form-urlencoded",
      null,
      "multipart/form-data",
      "multipart/form-data; boundary=",
      "multipart/form-data; boundary=a{b}",
      `multipart/form-data; boundary=${"b".repeat(71)}`,
      'multipart/form-data; boundary="ends with space "',
      "multipart/form-data; boundary=one; boundary=two",
      "text/plain; boundary=zz",
    ];
    for (const contentType of refusedTypes) {
      const { stream, state } = trackedSource(["archive=x"]);
      const read = readUploadFormWithin(requestOf(stream, contentType ?? undefined), 5_000);
      await expect(read).rejects.toBeInstanceOf(UnsupportedMediaTypeError);
      await expect(read).rejects.toMatchObject({ status: 415, message: "Upload must be multipart/form-data." });
      expect(state).toEqual({ pulls: 0, cancelled: true });
    }
  });

  test("a quoted boundary, a 70-character one and a media type in any case are accepted", async () => {
    for (const [boundary, header] of [
      ["a b'c(1)+_,-./:=?", 'multipart/form-data; boundary="a b\'c(1)+_,-./:=?"'],
      ["z".repeat(70), `multipart/form-data; boundary=${"z".repeat(70)}`],
      ["zz", "Multipart/Form-Data; BOUNDARY=zz; charset=utf-8"],
    ] as const) {
      const form = await readUploadFormWithin(requestOf(trackedSource([multipartOf(boundary, 2)]).stream, header), 5_000);
      expect([...form.keys()]).toEqual(["f0", "f1"]);
    }
  });

  test("a form with more parts than the cap is a 400, cancelled, and no form is returned", async () => {
    const { stream, state } = trackedSource([multipartOf("zz", MAX_UPLOAD_FORM_PARTS + 1), "never read"]);
    const read = readUploadFormWithin(requestOf(stream, "multipart/form-data; boundary=zz"), 5_000);
    await expect(read).rejects.toThrow("Upload form has too many fields; nothing was kept.");
    await expect(read).rejects.not.toBeInstanceOf(TypeError);
    expect(state.cancelled).toBe(true);
  });

  test("a delimiter cut between two chunks is counted once", async () => {
    // Every delimiter is cut after its third byte, so each one spans two chunks.
    const cutAtDelimiters = (body: string, boundary: string) => {
      const chunks: string[] = [];
      let from = 0;
      for (let at = body.indexOf(`--${boundary}`); at !== -1; at = body.indexOf(`--${boundary}`, at + 1)) {
        chunks.push(body.slice(from, at + 3));
        from = at + 3;
      }
      return [...chunks, body.slice(from)];
    };
    const boundary = "cut-here-boundary";
    const header = `multipart/form-data; boundary=${boundary}`;
    const atCap = cutAtDelimiters(multipartOf(boundary, MAX_UPLOAD_FORM_PARTS), boundary);
    expect(atCap.length).toBe(MAX_UPLOAD_FORM_PARTS + 2);
    const form = await readUploadFormWithin(requestOf(trackedSource(atCap).stream, header), 5_000);
    expect([...form.keys()]).toHaveLength(MAX_UPLOAD_FORM_PARTS);

    const overCap = cutAtDelimiters(multipartOf(boundary, MAX_UPLOAD_FORM_PARTS + 1), boundary);
    const { stream, state } = trackedSource(overCap);
    await expect(readUploadFormWithin(requestOf(stream, header), 5_000)).rejects.toThrow("too many fields");
    expect(state.cancelled).toBe(true);
  });

  test("an archive whose bytes hold the boundary mid-line is one part, read byte for byte however the body is cut", async () => {
    const tmp = mkdtempSync(join(tmpdir(), "aeion-boundary-zip-"));
    try {
      const zip = zipHoldingBoundary(tmp);
      expect(occurrences(zip, `--${BOUNDARY_IN_ZIP}`)).toBeGreaterThan(MAX_UPLOAD_FORM_PARTS + 1);
      const body = Buffer.from(archiveBody(BOUNDARY_IN_ZIP, zip));
      const dashBoundary = `--${BOUNDARY_IN_ZIP}`;
      // Cut right after every boundary, so the bytes that tell a delimiter from content come later. Each
      // chunk is a copy of its own.
      const cutAfterBoundaries: Uint8Array[] = [];
      let from = 0;
      for (let at = body.indexOf(dashBoundary); at !== -1; at = body.indexOf(dashBoundary, at + 1)) {
        cutAfterBoundaries.push(new Uint8Array(body.subarray(from, at + dashBoundary.length)));
        from = at + dashBoundary.length;
      }
      cutAfterBoundaries.push(new Uint8Array(body.subarray(from)));
      const oneByteEach = Array.from(body, (byte) => new Uint8Array([byte]));
      for (const chunks of [[new Uint8Array(body)], cutAfterBoundaries, oneByteEach]) {
        const form = await readUploadFormWithin(
          requestOf(trackedSource(chunks).stream, `multipart/form-data; boundary=${BOUNDARY_IN_ZIP}`),
          5_000,
        );
        expect([...form.keys()]).toEqual(["archive"]);
        const file = form.get("archive") as File;
        expect(file.name).toBe("src.zip");
        expect(new Uint8Array(await file.arrayBuffer())).toEqual(zip);
      }
    } finally {
      rmSync(tmp, { recursive: true, force: true });
    }
  });

  test("delimiters a looser parser might read still count: after a bare LF, mid-line, or past the close", async () => {
    const over = MAX_UPLOAD_FORM_PARTS + 1;
    for (const body of [
      multipartOf("zz", over).replaceAll("\r\n", "\n"),
      multipartOf("zz", over).replaceAll("\r\n--zz", "--zz"),
      multipartOf("zz", 1) + multipartOf("zz", MAX_UPLOAD_FORM_PARTS),
    ]) {
      const { stream, state } = trackedSource([body]);
      await expect(readUploadFormWithin(requestOf(stream, "multipart/form-data; boundary=zz"), 5_000)).rejects.toThrow(
        "Upload form has too many fields; nothing was kept.",
      );
      expect(state.cancelled).toBe(true);
    }
  });

  test("a boundary in the body's last bytes is judged at its end", async () => {
    // Five openings, the most the cap allows, then a boundary the body ends on, its next bytes never sent.
    const body = multipartOf("zz", MAX_UPLOAD_FORM_PARTS + 1).replaceAll("\r\n--zz", "--zz").slice(0, -"--\r\n".length);
    expect(body.endsWith("--zz")).toBe(true);
    const read = readUploadFormWithin(requestOf(trackedSource([body]).stream, "multipart/form-data; boundary=zz"), 5_000);
    await expect(read).rejects.toThrow("Upload form has too many fields; nothing was kept.");
  });

  test("without a deadline (null or Infinity) no timer is set: a body that arrives late still parses", async () => {
    for (const deadlineMs of [null, Number.POSITIVE_INFINITY]) {
      // Each chunk waits 30 ms: a timer set from Infinity would fire at once and fail the read.
      const { stream } = trackedSource([multipartOf("zz", 1)], 30);
      const form = await readUploadFormWithin(requestOf(stream, "multipart/form-data; boundary=zz"), deadlineMs);
      expect(form.get("f0")).toBe("v0");
    }
  });

  test("a body that is not multipart is a plain 400 error, not a server fault", async () => {
    const read = readUploadFormWithin(requestOf("not a form", "multipart/form-data; boundary=zz"), 5_000);
    await expect(read).rejects.toThrow("not valid multipart form data");
    await expect(read).rejects.not.toBeInstanceOf(TypeError);
  });
});

describe("Bounded helper output", () => {
  const streamOf = (chunks: Uint8Array[]) =>
    new ReadableStream<Uint8Array>({
      start(controller) {
        for (const chunk of chunks) controller.enqueue(chunk);
        controller.close();
      },
    });

  test("output under the cap is returned whole, a character split across chunks included", async () => {
    let overflows = 0;
    const bytes = new TextEncoder().encode('{"a.txt": "café"}');
    // "é" is two bytes; the split lands between them.
    const split = bytes.indexOf(0xc3) + 1;
    const text = await readHelperOutput(streamOf([bytes.slice(0, split), bytes.slice(split)]), bytes.length, () => {
      overflows += 1;
    });
    expect(text).toBe('{"a.txt": "café"}');
    expect(overflows).toBe(0);
  });

  test("output past the cap stops the helper once, cancels the stream and is a 413", async () => {
    let overflows = 0;
    let cancelled = false;
    // An endless producer: only the cap ends the read.
    const endless = new ReadableStream<Uint8Array>({
      pull(controller) {
        controller.enqueue(new Uint8Array(1024));
      },
      cancel() {
        cancelled = true;
      },
    });
    const read = readHelperOutput(endless, 10 * 1024, () => {
      overflows += 1;
    });
    await expect(read).rejects.toBeInstanceOf(PayloadTooLargeError);
    expect(overflows).toBe(1);
    expect(cancelled).toBe(true);
  });

  // A plain Error is answered 400 like every other helper failure; a parse error must not leak through.
  function failureOf(stdout: string, code: number): Error {
    try {
      parseHelperResult(stdout, code);
    } catch (err) {
      return err as Error;
    }
    throw new Error("expected a helper failure");
  }

  test("a failed helper's result cut short, then its error line, gives that error", () => {
    const err = failureOf('{"files": {"src/a.ts": "export const a\n{"error": "MemoryError: the import exceeds the memory limit of this run."}', 1);
    expect(err.constructor).toBe(Error);
    expect(err.message).toBe("MemoryError: the import exceeds the memory limit of this run.");
  });

  test("a failed helper whose output does not parse at all is a short, plain helper failure", () => {
    for (const stdout of ['{"files": {"src/a.ts": "export const a', '{"files": {}}\nTraceback (most recent call last)', '{"files": {}}']) {
      const err = failureOf(stdout, 1);
      expect(err.constructor).toBe(Error);
      expect(err.message).toBe("OpenShell helper failed (1); its result could not be read.");
      expect(err.message).not.toContain("src/a.ts");
    }
  });

  test("a successful helper's result and a failed helper's lone error line read as before", () => {
    expect(parseHelperResult<{ fileCount: number }>('{"fileCount": 2}', 0)).toEqual({ fileCount: 2 });
    expect(failureOf('\n{"error": "ValueError: bad archive"}', 1).message).toBe("ValueError: bad archive");
    expect(failureOf('{"error": "ValueError: bad archive"}', 0).message).toBe("ValueError: bad archive");
  });
});

describe("Request body policy", () => {
  // A request body that records whether it was read or cancelled; it is read only when asked.
  function trackedBody(chunks: string[]) {
    const state = { pulls: 0, cancelled: false };
    const queue = chunks.map((chunk) => new TextEncoder().encode(chunk));
    const stream = new ReadableStream<Uint8Array>(
      {
        pull(controller) {
          state.pulls += 1;
          const next = queue.shift();
          if (next) controller.enqueue(next);
          else controller.close();
        },
        cancel() {
          state.cancelled = true;
        },
      },
      { highWaterMark: 0 },
    );
    return { stream, state };
  }

  async function sendRaw(method: string, path: string, body: BodyInit | null, headers: Record<string, string> = {}) {
    const res = await app.handle(new Request(`http://127.0.0.1${path}`, { method, headers, body }));
    return { status: res.status, json: (await res.json().catch(() => null)) as Record<string, any> | null };
  }

  const loginBody = JSON.stringify({ email: "nobody@aeion.test", password: "wrong-passphrase-1" });

  test("a body that is not JSON is a 415 on every route, signed in or not, cancelled before any read", async () => {
    const routes = [
      ["POST", "/api/auth/login"],
      ["POST", "/api/auth/register"],
      // Signed-in routes, called without a session: the body is refused before the session is checked.
      ["POST", "/api/projects"],
      ["PATCH", "/api/projects/p1/cards/c1"],
      ["POST", "/api/v1/builder/projects/demo/feedback"],
      // A route that takes no body.
      ["POST", "/api/auth/logout"],
    ] as const;
    const types = [
      "application/x-www-form-urlencoded",
      "multipart/form-data; boundary=zz",
      "text/plain;charset=UTF-8",
      "application/octet-stream",
    ];
    for (const [method, path] of routes) {
      for (const contentType of types) {
        const { stream, state } = trackedBody(["a=1&b=2"]);
        const res = await sendRaw(method, path, stream, { "content-type": contentType });
        expect(res.status).toBe(415);
        expect(res.json!.error).toBe("Request body must be application/json.");
        expect(state).toEqual({ pulls: 0, cancelled: true });
      }
    }
  });

  test("a JSON body past 1 MiB is a 413: when declared, before any read; when streamed, at the first chunk past it", async () => {
    const declared = trackedBody(["{}"]);
    const refused = await sendRaw("POST", "/api/auth/login", declared.stream, {
      "content-type": "application/json",
      "content-length": String(MAX_JSON_BODY_BYTES + 1),
    });
    expect(refused.status).toBe(413);
    expect(refused.json!.error).toBe("Request body exceeds the 1 MiB limit.");
    expect(declared.state).toEqual({ pulls: 0, cancelled: true });

    // One byte past the bound, with its length declared by the request itself.
    const overByOne = await sendRaw("POST", "/api/auth/login", loginBody + " ".repeat(MAX_JSON_BODY_BYTES - loginBody.length + 1), {
      "content-type": "application/json",
    });
    expect(overByOne.status).toBe(413);

    // No declared length, on a signed-in route without a session: only the bound ends the read.
    const CHUNK = 64 * 1024;
    let sent = 0;
    let cancelled = false;
    const endless = new ReadableStream<Uint8Array>({
      pull(controller) {
        sent += CHUNK;
        controller.enqueue(new Uint8Array(CHUNK).fill(0x20));
      },
      cancel() {
        cancelled = true;
      },
    });
    const streamed = await sendRaw("POST", "/api/projects", endless, { "content-type": "application/json" });
    expect(streamed.status).toBe(413);
    expect(cancelled).toBe(true);
    // The read stopped at the first chunk past the bound, give or take what the stream had queued.
    expect(sent).toBeLessThanOrEqual(MAX_JSON_BODY_BYTES + 4 * CHUNK);
  });

  test("a JSON body within 1 MiB parses as before: parameters, any case, a byte order mark, exactly at the bound", async () => {
    const atBound = loginBody + " ".repeat(MAX_JSON_BODY_BYTES - loginBody.length);
    expect(new TextEncoder().encode(atBound).byteLength).toBe(MAX_JSON_BODY_BYTES);
    for (const [body, contentType] of [
      [loginBody, "application/json"],
      [loginBody, "Application/JSON; charset=utf-8"],
      [`\uFEFF${loginBody}`, "application/json"],
      [atBound, "application/json"],
    ] as const) {
      const res = await sendRaw("POST", "/api/auth/login", body, { "content-type": contentType });
      // Parsed and validated: the credentials are checked, and are wrong.
      expect(res.status).toBe(401);
      expect(res.json!.error).toBe("Invalid email or password.");
    }
    // JSON that does not parse is still a plain 400.
    const malformed = await sendRaw("POST", "/api/auth/login", "{not json", { "content-type": "application/json" });
    expect(malformed.status).toBe(400);
    expect(malformed.json!.error).toBe("Request body could not be parsed.");
  });

  test("nothing to parse is no body: none, an empty JSON one, or one without a content type, which is never read", async () => {
    // A route that takes no body answers as it did.
    expect((await sendRaw("POST", "/api/auth/logout", null)).status).toBe(200);
    expect((await sendRaw("POST", "/api/auth/logout", "", { "content-type": "application/json" })).status).toBe(200);
    const typeless = trackedBody(["a=1&b=2"]);
    expect((await sendRaw("POST", "/api/auth/logout", typeless.stream)).status).toBe(200);
    expect(typeless.state.pulls).toBe(0);
    // A route that takes a body finds none: a validation error, not a parse error.
    const empty = await sendRaw("POST", "/api/auth/login", "", { "content-type": "application/json" });
    expect(empty.status).toBe(422);
  });
});
