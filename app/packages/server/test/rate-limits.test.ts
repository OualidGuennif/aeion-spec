// Spec: knowledge/components/aeion-engine.md
// The bounds on pre-auth endpoints: per-client windows, the invite cap, the login backoff,
// the hashing gate and the invite snapshot budget with its import reservations.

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
  readTrustedProxyHops,
  resetAuthLimitsForTests,
  TooManyRequestsError,
  trustedProxyHopsNotice,
} from "../src/auth/limits.ts";
import { loginUser, UnauthorizedError } from "../src/auth/service.ts";
import { createInviteWorkspace, getInviteCount, MAX_ACTIVE_INVITES } from "../src/db/repository.ts";
import {
  clearInviteSandboxes,
  ingestGithubSource,
  ingestUploadedArchive,
  INVITE_IMPORT_PEAK_BYTES,
  INVITE_SNAPSHOT_BUDGET_BYTES,
  inviteImportBytesReservedNow,
  inviteSnapshotBytes,
  keepInviteSnapshot,
  listSandboxFiles,
  MAX_INVITE_IMPORT_OUTPUT_BYTES,
  PayloadTooLargeError,
  readHelperOutput,
  releaseInviteImport,
  reserveInviteImport,
} from "../src/openshell/service.ts";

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

describe("Invite snapshot RAM budget", () => {
  const garbage = new TextEncoder().encode("not an archive");

  test("two reservations fill the budget and a third import is refused before any helper runs", async () => {
    const reservedBase = inviteImportBytesReservedNow();
    const first = reserveInviteImport("proj_reserve_first");
    const second = reserveInviteImport("proj_reserve_second");
    try {
      expect(inviteImportBytesReservedNow()).toBe(reservedBase + 2 * INVITE_IMPORT_PEAK_BYTES);
      expect(() => reserveInviteImport("proj_reserve_full")).toThrow(TooManyRequestsError);
      // A 429 here means the refusal came first: a helper run would fail on these inputs in another way.
      await expect(
        ingestUploadedArchive({
          projectId: "proj_reserve_full",
          sessionMode: "invite",
          ownerSessionId: "inv_sess_reserve_full",
          filename: "full.zip",
          archiveBytes: garbage,
        }),
      ).rejects.toBeInstanceOf(TooManyRequestsError);
      await expect(
        ingestGithubSource({
          projectId: "proj_reserve_full",
          sessionMode: "invite",
          ownerSessionId: "inv_sess_reserve_full",
          sourceKind: "github_public",
          repoUrl: "https://github.com/example/example",
        }),
      ).rejects.toBeInstanceOf(TooManyRequestsError);
    } finally {
      releaseInviteImport(first);
      releaseInviteImport(second);
    }
    // Releasing twice changes nothing.
    releaseInviteImport(first);
    expect(inviteImportBytesReservedNow()).toBe(reservedBase);
  });

  test("a failing import releases its reservation", async () => {
    const reservedBase = inviteImportBytesReservedNow();
    const usedBase = inviteSnapshotBytes();
    let failure: unknown = null;
    try {
      await ingestUploadedArchive({
        projectId: "proj_reserve_fail",
        sessionMode: "invite",
        ownerSessionId: "inv_sess_reserve_missing",
        filename: "broken.zip",
        archiveBytes: garbage,
      });
    } catch (err) {
      failure = err;
    }
    expect(failure).toBeInstanceOf(Error);
    expect(failure).not.toBeInstanceOf(TooManyRequestsError);
    expect(inviteImportBytesReservedNow()).toBe(reservedBase);
    expect(inviteSnapshotBytes()).toBe(usedBase);
  }, 60_000);

  test("a result larger than its reservation that would pass the budget is refused; the previous snapshot stays", () => {
    const owner = `inv_sess_over_${crypto.randomUUID()}`;
    // One shared 1 MiB string: counted once per file, stored once.
    const mib = "x".repeat(1024 * 1024);
    const files = (count: number) => Object.fromEntries(Array.from({ length: count }, (_, i) => [`f${i}.txt`, mib]));
    const entry = (fileMap: Record<string, string>) => ({
      sessionMode: "invite" as const,
      ownerSessionId: owner,
      files: fileMap,
      summary: {} as OpenShellScanSummary,
    });
    const usedBase = inviteSnapshotBytes();
    const reservedBase = inviteImportBytesReservedNow();
    try {
      keepInviteSnapshot("proj_over_a", entry({ "a.txt": "x".repeat(95) }), reserveInviteImport("proj_over_a"));
      const other = reserveInviteImport("proj_over_other");
      const mine = reserveInviteImport("proj_over_a");
      try {
        // 270 MiB is more than the 248 MiB reserved, and with the other 248 MiB it passes 512 MiB.
        expect(() => keepInviteSnapshot("proj_over_a", entry(files(270)), mine)).toThrow(TooManyRequestsError);
        expect(mine.open).toBe(false);
        expect(inviteImportBytesReservedNow()).toBe(reservedBase + INVITE_IMPORT_PEAK_BYTES);
        expect(inviteSnapshotBytes()).toBe(usedBase + 100);
        expect(listSandboxFiles("proj_over_a")).toEqual(["a.txt"]);
      } finally {
        releaseInviteImport(other);
        releaseInviteImport(mine);
      }
    } finally {
      clearInviteSandboxes(owner);
    }
    expect(inviteSnapshotBytes()).toBe(usedBase);
    expect(inviteImportBytesReservedNow()).toBe(reservedBase);
  });

  test("a result within its reservation is kept even when other reservations fill the rest", () => {
    const owner = `inv_sess_within_${crypto.randomUUID()}`;
    const mib = "x".repeat(1024 * 1024);
    // 247 files of 1 MiB plus their short paths stay under the 248 MiB reservation.
    const fileMap = Object.fromEntries(Array.from({ length: 247 }, (_, i) => [`f${i}.txt`, mib]));
    const usedBase = inviteSnapshotBytes();
    const reservedBase = inviteImportBytesReservedNow();
    const other = reserveInviteImport("proj_within_other");
    const mine = reserveInviteImport("proj_within_a");
    try {
      expect(() => reserveInviteImport("proj_within_third")).toThrow(TooManyRequestsError);
      keepInviteSnapshot(
        "proj_within_a",
        { sessionMode: "invite", ownerSessionId: owner, files: fileMap, summary: {} as OpenShellScanSummary },
        mine,
      );
      expect(inviteSnapshotBytes()).toBeGreaterThan(usedBase + 247 * 1024 * 1024);
      expect(inviteImportBytesReservedNow()).toBe(reservedBase + INVITE_IMPORT_PEAK_BYTES);
    } finally {
      releaseInviteImport(other);
      clearInviteSandboxes(owner);
    }
    expect(inviteSnapshotBytes()).toBe(usedBase);
    expect(inviteImportBytesReservedNow()).toBe(reservedBase);
  });

  test("a kept import turns its reservation into its real bytes; replacement and teardown release them", () => {
    const owner = `inv_sess_budget_${crypto.randomUUID()}`;
    const entry = (text: string) => ({
      sessionMode: "invite" as const,
      ownerSessionId: owner,
      files: { "a.txt": text },
      summary: {} as OpenShellScanSummary,
    });
    // Other test files may hold snapshots in this process: measure from where they leave off.
    const usedBase = inviteSnapshotBytes();
    const reservedBase = inviteImportBytesReservedNow();
    try {
      const first = reserveInviteImport("proj_budget_a");
      // Path bytes count too: "a.txt" is 5 bytes, so this entry is 100.
      keepInviteSnapshot("proj_budget_a", entry("x".repeat(95)), first);
      expect(first.open).toBe(false);
      expect(inviteImportBytesReservedNow()).toBe(reservedBase);
      expect(inviteSnapshotBytes()).toBe(usedBase + 100);

      // A replacement counts only its own bytes; UTF-8 bytes, not characters.
      const second = reserveInviteImport("proj_budget_a");
      keepInviteSnapshot("proj_budget_a", entry("é".repeat(72) + "x"), second);
      expect(inviteSnapshotBytes()).toBe(usedBase + 150);
      expect(inviteImportBytesReservedNow()).toBe(reservedBase);
      expect(listSandboxFiles("proj_budget_a")).toEqual(["a.txt"]);
    } finally {
      clearInviteSandboxes(owner);
    }
    expect(inviteSnapshotBytes()).toBe(usedBase);
    expect(listSandboxFiles("proj_budget_a")).toEqual([]);
  });

  test("the peak reservation covers five output caps, and two imports fit the budget", () => {
    expect(INVITE_IMPORT_PEAK_BYTES).toBeGreaterThanOrEqual(5 * MAX_INVITE_IMPORT_OUTPUT_BYTES);
    expect(2 * INVITE_IMPORT_PEAK_BYTES).toBeLessThanOrEqual(INVITE_SNAPSHOT_BUDGET_BYTES);
  });

  describe("re-import admission", () => {
    const mib = "x".repeat(1024 * 1024);
    const filesOf = (count: number) =>
      Object.fromEntries(Array.from({ length: count }, (_, i) => [`f${i}.txt`, mib]));
    const entryFor = (owner: string, files: Record<string, string>) => ({
      sessionMode: "invite" as const,
      ownerSessionId: owner,
      files,
      summary: {} as OpenShellScanSummary,
    });

    test("another project is refused while a large snapshot fills the budget; the owner's re-import releases it", () => {
      const owner = `inv_sess_replace_${crypto.randomUUID()}`;
      const usedBase = inviteSnapshotBytes();
      const reservedBase = inviteImportBytesReservedNow();
      let mine: ReturnType<typeof reserveInviteImport> | null = null;
      try {
        // 270 MiB kept leaves less than one peak free.
        keepInviteSnapshot("proj_replace_p", entryFor(owner, filesOf(270)), reserveInviteImport("proj_replace_p"));
        const keptBytes = inviteSnapshotBytes() - usedBase;
        expect(keptBytes).toBeGreaterThan(INVITE_SNAPSHOT_BUDGET_BYTES - INVITE_IMPORT_PEAK_BYTES);

        expect(() => reserveInviteImport("proj_replace_q")).toThrow(TooManyRequestsError);
        expect(inviteSnapshotBytes()).toBe(usedBase + keptBytes);
        expect(listSandboxFiles("proj_replace_p")).toHaveLength(270);
        expect(inviteImportBytesReservedNow()).toBe(reservedBase);

        mine = reserveInviteImport("proj_replace_p");
        expect(mine.open).toBe(true);
        expect(inviteSnapshotBytes()).toBe(usedBase);
        expect(listSandboxFiles("proj_replace_p")).toEqual([]);
        expect(inviteImportBytesReservedNow()).toBe(reservedBase + INVITE_IMPORT_PEAK_BYTES);
      } finally {
        releaseInviteImport(mine);
        clearInviteSandboxes(owner);
      }
      expect(inviteSnapshotBytes()).toBe(usedBase);
      expect(inviteImportBytesReservedNow()).toBe(reservedBase);
    });

    test("a re-import is refused when releasing the project's snapshot would not make room; the snapshot stays", () => {
      const owner = `inv_sess_noroom_${crypto.randomUUID()}`;
      const usedBase = inviteSnapshotBytes();
      const reservedBase = inviteImportBytesReservedNow();
      const others: Array<ReturnType<typeof reserveInviteImport>> = [];
      try {
        keepInviteSnapshot("proj_noroom_p", entryFor(owner, { "a.txt": "x".repeat(95) }), reserveInviteImport("proj_noroom_p"));
        others.push(reserveInviteImport("proj_noroom_q"), reserveInviteImport("proj_noroom_r"));

        expect(() => reserveInviteImport("proj_noroom_p")).toThrow(TooManyRequestsError);
        expect(inviteSnapshotBytes()).toBe(usedBase + 100);
        expect(listSandboxFiles("proj_noroom_p")).toEqual(["a.txt"]);
        expect(inviteImportBytesReservedNow()).toBe(reservedBase + 2 * INVITE_IMPORT_PEAK_BYTES);
      } finally {
        for (const reservation of others) releaseInviteImport(reservation);
        clearInviteSandboxes(owner);
      }
      expect(inviteSnapshotBytes()).toBe(usedBase);
      expect(inviteImportBytesReservedNow()).toBe(reservedBase);
    });

    test("a re-import that fits as is keeps the previous snapshot until the new one is kept", () => {
      const owner = `inv_sess_fits_${crypto.randomUUID()}`;
      const usedBase = inviteSnapshotBytes();
      const reservedBase = inviteImportBytesReservedNow();
      let second: ReturnType<typeof reserveInviteImport> | null = null;
      try {
        keepInviteSnapshot("proj_fits_p", entryFor(owner, { "a.txt": "x".repeat(95) }), reserveInviteImport("proj_fits_p"));

        second = reserveInviteImport("proj_fits_p");
        expect(listSandboxFiles("proj_fits_p")).toEqual(["a.txt"]);
        expect(inviteSnapshotBytes()).toBe(usedBase + 100);

        keepInviteSnapshot("proj_fits_p", entryFor(owner, { "b.txt": "y".repeat(45) }), second);
        expect(listSandboxFiles("proj_fits_p")).toEqual(["b.txt"]);
        expect(inviteSnapshotBytes()).toBe(usedBase + 50);
        expect(inviteImportBytesReservedNow()).toBe(reservedBase);
      } finally {
        releaseInviteImport(second);
        clearInviteSandboxes(owner);
      }
      expect(inviteSnapshotBytes()).toBe(usedBase);
      expect(inviteImportBytesReservedNow()).toBe(reservedBase);
    });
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
});
