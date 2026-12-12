// Spec: knowledge/components/aeion-engine.md
// The bounds on pre-auth endpoints: per-client windows, the invite cap, the email backoff,
// the hashing gate and the invite snapshot budget.

process.env.AEION_PERSISTENT_DB = ":memory:";
process.env.AEION_LLM = "mock";
process.env.AEION_SKIP_GITHUB_API = "1";

import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import type { OpenShellScanSummary } from "@aeion-spec/shared";
import { app } from "../src/app.ts";
import {
  clientKeyFor,
  clientLimits,
  ConcurrencyGate,
  FixedWindowLimiter,
  LoginBackoff,
  resetAuthLimitsForTests,
  TooManyRequestsError,
} from "../src/auth/limits.ts";
import { getInviteCount, MAX_ACTIVE_INVITES } from "../src/db/repository.ts";
import {
  assertInviteSnapshotRoom,
  clearInviteSandboxes,
  inviteSnapshotBytes,
  keepInviteSnapshot,
  listSandboxFiles,
} from "../src/openshell/service.ts";

let nowMs = 1_800_000_000_000;

beforeEach(() => {
  nowMs = 1_800_000_000_000;
  resetAuthLimitsForTests(() => nowMs);
});

// Later test files in the same process start from empty windows and the real clock.
afterEach(() => {
  resetAuthLimitsForTests();
});

async function post(path: string, opts: { body?: unknown; client?: string; session?: string } = {}) {
  const headers = new Headers();
  if (opts.body !== undefined) headers.set("content-type", "application/json");
  if (opts.client) headers.set("x-forwarded-for", opts.client);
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

describe("Per-client limits on pre-auth endpoints", () => {
  test("a login burst from one client is refused with Retry-After; another client is not", async () => {
    // Distinct emails, so the per-email backoff never triggers here.
    for (let i = 0; i < 10; i++) {
      const res = await post("/api/auth/login", {
        body: { email: `burst-${i}@aeion.test`, password: "wrong-passphrase-1" },
        client: "192.0.2.10",
      });
      expect(res.status).toBe(401);
    }
    const refused = await post("/api/auth/login", {
      body: { email: "burst-x@aeion.test", password: "wrong-passphrase-1" },
      client: "192.0.2.10",
    });
    expect(refused.status).toBe(429);
    expect(refused.retryAfter).toBe("60");

    const other = await post("/api/auth/login", {
      body: { email: "burst-y@aeion.test", password: "wrong-passphrase-1" },
      client: "192.0.2.11",
    });
    expect(other.status).toBe(401);

    // Once the window elapses the first client is counted afresh.
    nowMs += 60_000;
    const again = await post("/api/auth/login", {
      body: { email: "burst-z@aeion.test", password: "wrong-passphrase-1" },
      client: "192.0.2.10",
    });
    expect(again.status).toBe(401);
  });

  test("the client key is the rightmost forwarded entry, else the peer, else unknown, and is length-capped", () => {
    expect(clientKeyFor(new Headers({ "x-forwarded-for": "203.0.113.9, 192.0.2.1" }), "127.0.0.1")).toBe("192.0.2.1");
    expect(clientKeyFor(new Headers(), "127.0.0.1")).toBe("127.0.0.1");
    expect(clientKeyFor(new Headers({ "x-forwarded-for": " , " }), undefined)).toBe("unknown");
    expect(clientKeyFor(new Headers({ "x-forwarded-for": "a".repeat(5000) }), undefined).length).toBe(200);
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
    for (let i = 0; i < 5_000; i++) backoff.recordFailure(`user-${i}@aeion.test`);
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
      // One distinct client per invite keeps the per-client window out of this test.
      const room = MAX_ACTIVE_INVITES - getInviteCount();
      for (let i = 0; i < room; i++) {
        const res = await post("/api/auth/invite", { client: `198.51.100.${i}` });
        expect(res.status).toBe(200);
        tokens.push(res.json!.sessionToken);
      }
      expect(getInviteCount()).toBe(MAX_ACTIVE_INVITES);

      const refused = await post("/api/auth/invite", { client: "203.0.113.1" });
      expect(refused.status).toBe(429);
      expect(refused.retryAfter).toBe("60");
      expect(refused.json!.error).toContain("Invite capacity reached");
      expect(getInviteCount()).toBe(MAX_ACTIVE_INVITES);

      await post("/api/auth/logout", { session: tokens.pop()! });
      const freed = await post("/api/auth/invite", { client: "203.0.113.2" });
      expect(freed.status).toBe(200);
      tokens.push(freed.json!.sessionToken);
    } finally {
      for (const token of tokens) await post("/api/auth/logout", { session: token });
    }
  });
});

describe("Per-email login backoff", () => {
  test("five failures lock even the right password until the window passes; success resets", async () => {
    // A new client per request keeps the per-client window out of this test.
    let n = 0;
    const client = () => `192.0.2.${++n}`;
    const email = `backoff-${crypto.randomUUID()}@aeion.test`;
    const password = "strong-passphrase-2026!";
    const reg = await post("/api/auth/register", { body: { email, password, displayName: "backoff" }, client: client() });
    expect(reg.status).toBe(200);

    for (let i = 0; i < 5; i++) {
      const bad = await post("/api/auth/login", { body: { email, password: "wrong-passphrase-1" }, client: client() });
      expect(bad.status).toBe(401);
    }
    // Locked before the password is checked: even the right one is refused.
    const locked = await post("/api/auth/login", { body: { email, password }, client: client() });
    expect(locked.status).toBe(429);
    expect(locked.retryAfter).toBe("60");

    const otherEmail = await post("/api/auth/login", {
      body: { email: "someone-else@aeion.test", password: "wrong-passphrase-1" },
      client: client(),
    });
    expect(otherEmail.status).toBe(401);

    nowMs += 60_000;
    const ok = await post("/api/auth/login", { body: { email, password }, client: client() });
    expect(ok.status).toBe(200);

    // After a success, four failures do not lock: the count started again.
    for (let i = 0; i < 4; i++) {
      const bad = await post("/api/auth/login", { body: { email, password: "wrong-passphrase-1" }, client: client() });
      expect(bad.status).toBe(401);
    }
    const stillOpen = await post("/api/auth/login", { body: { email, password }, client: client() });
    expect(stillOpen.status).toBe(200);
  });

  test("the lock doubles up to 15 minutes, for unknown emails too, and ignores case and spaces", () => {
    const backoff = new LoginBackoff();
    const email = "nobody@aeion.test";
    for (let i = 0; i < 5; i++) backoff.recordFailure(email);
    const retryAfter = () => {
      try {
        backoff.check(` ${email.toUpperCase()} `);
        return 0;
      } catch (err) {
        return (err as TooManyRequestsError).retryAfterSeconds;
      }
    };
    expect(retryAfter()).toBe(60);
    // Each failure right after a lock ends doubles the next lock.
    let lockSeconds = 60;
    for (const seconds of [120, 240, 480, 900, 900]) {
      nowMs += lockSeconds * 1000;
      expect(retryAfter()).toBe(0);
      backoff.recordFailure(email);
      expect(retryAfter()).toBe(seconds);
      lockSeconds = seconds;
    }
    backoff.recordSuccess(email);
    expect(retryAfter()).toBe(0);

    // A record idle for 15 minutes past its lock is forgotten: one failure no longer locks.
    for (let i = 0; i < 5; i++) backoff.recordFailure(email);
    nowMs += 60_000 + 15 * 60_000;
    backoff.recordFailure(email);
    expect(retryAfter()).toBe(0);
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

describe("Invite snapshot RAM budget", () => {
  test("refuses past the budget; replacement and teardown release the bytes", () => {
    const owner = `inv_sess_budget_${crypto.randomUUID()}`;
    const entry = (text: string) => ({
      sessionMode: "invite" as const,
      ownerSessionId: owner,
      files: { "a.txt": text },
      summary: {} as OpenShellScanSummary,
    });
    // Other test files may hold snapshots in this process: the budget sits on top of them.
    const base = inviteSnapshotBytes();
    const budget = base + 250;
    try {
      // Path bytes count too: "a.txt" is 5 bytes, so each entry below is 100.
      keepInviteSnapshot("proj_budget_a", entry("x".repeat(95)), budget);
      keepInviteSnapshot("proj_budget_b", entry("x".repeat(95)), budget);
      expect(inviteSnapshotBytes()).toBe(base + 200);

      expect(() => keepInviteSnapshot("proj_budget_c", entry("x".repeat(95)), budget)).toThrow(TooManyRequestsError);
      expect(listSandboxFiles("proj_budget_c")).toEqual([]);
      expect(inviteSnapshotBytes()).toBe(base + 200);

      // A replacement counts only what it adds over the entry it replaces; UTF-8 bytes, not characters.
      keepInviteSnapshot("proj_budget_a", entry("é".repeat(72) + "x"), budget);
      expect(inviteSnapshotBytes()).toBe(base + 250);
      expect(() => keepInviteSnapshot("proj_budget_a", entry("x".repeat(200)), budget)).toThrow(TooManyRequestsError);
      expect(inviteSnapshotBytes()).toBe(base + 250);
      expect(() => assertInviteSnapshotRoom(budget)).toThrow(TooManyRequestsError);
    } finally {
      clearInviteSandboxes(owner);
    }
    expect(inviteSnapshotBytes()).toBe(base);
    expect(listSandboxFiles("proj_budget_a")).toEqual([]);
    expect(() => assertInviteSnapshotRoom(budget)).not.toThrow();
  });
});
