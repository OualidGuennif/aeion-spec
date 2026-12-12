// Spec: knowledge/components/aeion-engine.md
// Bounds on the endpoints a caller reaches before signing in: per-client request windows, a login
// backoff per client and email, and one concurrency gate for password hashing. State is in-process memory only, and
// every map is capped so that a stream of new keys cannot grow it. Imports nothing from the store, so
// the repository and the OpenShell service can raise the same 429 error.

const MAX_TRACKED_KEYS = 10_000;
const MAX_KEY_LENGTH = 200;
const LOCK_AFTER_FAILURES = 5;
const FIRST_LOCK_MS = 60_000;
const MAX_LOCK_MS = 15 * 60_000;

export class TooManyRequestsError extends Error {
  readonly status = 429;
  readonly retryAfterSeconds: number;

  constructor(message: string, retryAfterSeconds: number) {
    super(message);
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

// Tests replace the clock to cross windows without waiting.
let clock: () => number = Date.now;

/** Reads AEION_TRUSTED_PROXY_HOPS: a non-negative integer, and anything else is 0 (trust no header). */
export function readTrustedProxyHops(raw: string | undefined): number {
  const text = raw?.trim() ?? "";
  if (!/^\d+$/.test(text)) return 0;
  const hops = Number(text);
  return Number.isSafeInteger(hops) ? hops : 0;
}

/**
 * The startup warning for AEION_TRUSTED_PROXY_HOPS, one line, or null when it is above 0. At 0 the
 * per-client limits cannot tell apart the clients that reach the API through the local Next.
 */
export function trustedProxyHopsNotice(raw: string | undefined): string | null {
  if (readTrustedProxyHops(raw) > 0) return null;
  const effect =
    "pre-auth rate limits key on the socket peer, so requests arriving through the local Next proxy share one bucket per endpoint; " +
    "set AEION_TRUSTED_PROXY_HOPS=1 behind one reverse proxy that appends to X-Forwarded-For.";
  const text = raw?.trim() ?? "";
  if (/^0*$/.test(text)) return `[aeion-spec] AEION_TRUSTED_PROXY_HOPS is 0: ${effect}`;
  // JSON quoting keeps the echoed value on one line.
  return `[aeion-spec] AEION_TRUSTED_PROXY_HOPS=${JSON.stringify(text.slice(0, 40))} is not a non-negative integer; it was ignored and treated as 0: ${effect}`;
}

// Reverse proxies in front of Next that append to X-Forwarded-For; Next itself never appends.
let trustedProxyHops = readTrustedProxyHops(process.env.AEION_TRUSTED_PROXY_HOPS);

function secondsUntil(untilMs: number, nowMs: number): number {
  return Math.max(1, Math.ceil((untilMs - nowMs) / 1000));
}

// Adds a new key to a capped map: expired entries go first, then the oldest.
function insertBounded<V>(
  map: Map<string, V>,
  key: string,
  value: V,
  isExpired: (entry: V) => boolean,
  maxKeys: number,
): void {
  if (map.size >= maxKeys) {
    for (const [k, entry] of map) if (isExpired(entry)) map.delete(k);
  }
  if (map.size >= maxKeys) {
    const oldest = map.keys().next().value;
    if (oldest !== undefined) map.delete(oldest);
  }
  map.set(key, value);
}

/** A fixed window per key: `limit` hits per `windowMs`; `hit` throws a 429 with the seconds left past it. */
export class FixedWindowLimiter {
  private readonly windows = new Map<string, { count: number; resetAtMs: number }>();
  private readonly limit: number;
  private readonly windowMs: number;
  private readonly maxKeys: number;

  constructor(limit: number, windowMs: number, maxKeys = MAX_TRACKED_KEYS) {
    this.limit = limit;
    this.windowMs = windowMs;
    this.maxKeys = maxKeys;
  }

  hit(key: string): void {
    const now = clock();
    const current = this.windows.get(key);
    // A new or elapsed window starts over, re-inserted so it counts as the newest key.
    if (!current || current.resetAtMs <= now) {
      this.windows.delete(key);
      insertBounded(this.windows, key, { count: 1, resetAtMs: now + this.windowMs }, (w) => w.resetAtMs <= now, this.maxKeys);
      return;
    }
    if (current.count >= this.limit) {
      throw new TooManyRequestsError("Too many requests; retry later.", secondsUntil(current.resetAtMs, now));
    }
    current.count += 1;
  }

  size(): number {
    return this.windows.size;
  }

  clear(): void {
    this.windows.clear();
  }
}

interface FailureRecord {
  failures: number;
  inFlight: number;
  lockedUntilMs: number;
  lastFailureMs: number;
}

/** One reserved login attempt; `LoginBackoff.finish` settles it exactly once. */
export interface LoginAttempt {
  key: string;
  settled: boolean;
}

export type LoginOutcome = "success" | "failure" | "error";

// A record outlives its lock by the longest lock, so a guesser who waits out each lock still climbs the doubling.
function isStale(record: FailureRecord, nowMs: number): boolean {
  return nowMs - Math.max(record.lockedUntilMs, record.lastFailureMs) >= MAX_LOCK_MS;
}

/**
 * Consecutive failed logins per client key and submitted email, whether or not an account exists.
 * `begin` reserves an attempt before any hashing and throws a 429 while locked, or while the attempts
 * in flight already use up those left before the next lock (5 - failures, then 1 per expired lock).
 * After five failures the pair is locked for 1 min, doubling up to 15 min; a success clears the record.
 */
export class LoginBackoff {
  private readonly records = new Map<string, FailureRecord>();
  private readonly maxKeys: number;

  constructor(maxKeys = MAX_TRACKED_KEYS) {
    this.maxKeys = maxKeys;
  }

  begin(clientKey: string, email: string): LoginAttempt {
    const now = clock();
    const key = `${clientKey}\n${emailKey(email)}`;
    let record = this.records.get(key);
    // A stale record with nothing in flight starts a fresh count, as if the pair had never failed.
    if (record && record.inFlight === 0 && isStale(record, now)) {
      this.records.delete(key);
      record = undefined;
    }
    if (record && record.lockedUntilMs > now) {
      throw new TooManyRequestsError("Too many failed sign-in attempts; retry later.", secondsUntil(record.lockedUntilMs, now));
    }
    if (!record) {
      record = { failures: 0, inFlight: 0, lockedUntilMs: 0, lastFailureMs: now };
      insertBounded(this.records, key, record, (r) => r.inFlight === 0 && isStale(r, now), this.maxKeys);
    }
    // Attempts already running count against those left, so a burst cannot outrun the lock.
    const allowed = record.failures < LOCK_AFTER_FAILURES ? LOCK_AFTER_FAILURES - record.failures : 1;
    if (record.inFlight >= allowed) {
      throw new TooManyRequestsError("Sign-in attempts already in progress; retry shortly.", 1);
    }
    record.inFlight += 1;
    return { key, settled: false };
  }

  finish(attempt: LoginAttempt, outcome: LoginOutcome): void {
    if (attempt.settled) return;
    attempt.settled = true;
    const record = this.records.get(attempt.key);
    // An evicted record has nothing left to release.
    if (!record) return;
    record.inFlight = Math.max(0, record.inFlight - 1);
    if (outcome === "success") {
      if (record.inFlight === 0) this.records.delete(attempt.key);
      else Object.assign(record, { failures: 0, lockedUntilMs: 0 });
      return;
    }
    // Only a wrong password counts; a busy gate or a hashing error just releases the slot.
    if (outcome === "error") {
      if (record.failures === 0 && record.inFlight === 0) this.records.delete(attempt.key);
      return;
    }
    const now = clock();
    // A failure landing while a lock is active never extends it.
    if (record.lockedUntilMs > now) return;
    record.failures += 1;
    record.lastFailureMs = now;
    if (record.failures >= LOCK_AFTER_FAILURES) {
      const lockMs = Math.min(FIRST_LOCK_MS * 2 ** (record.failures - LOCK_AFTER_FAILURES), MAX_LOCK_MS);
      record.lockedUntilMs = now + lockMs;
    }
  }

  size(): number {
    return this.records.size;
  }

  clear(): void {
    this.records.clear();
  }
}

function emailKey(email: string): string {
  return email.trim().toLowerCase().slice(0, MAX_KEY_LENGTH);
}

/** Runs at most `maxActive` tasks at once, queues up to `maxWaiting` more and refuses the rest with a 429. */
export class ConcurrencyGate {
  private active = 0;
  private readonly waiting: Array<() => void> = [];
  private readonly maxActive: number;
  private readonly maxWaiting: number;

  constructor(maxActive: number, maxWaiting: number) {
    this.maxActive = maxActive;
    this.maxWaiting = maxWaiting;
  }

  async run<T>(task: () => Promise<T>): Promise<T> {
    await this.acquire();
    try {
      return await task();
    } finally {
      this.release();
    }
  }

  private acquire(): Promise<void> {
    if (this.active < this.maxActive) {
      this.active += 1;
      return Promise.resolve();
    }
    if (this.waiting.length >= this.maxWaiting) {
      return Promise.reject(new TooManyRequestsError("Server busy; retry shortly.", 1));
    }
    return new Promise<void>((resolve) => this.waiting.push(() => resolve()));
  }

  // A released slot passes straight to the next waiter, so `active` never overshoots.
  private release(): void {
    const next = this.waiting.shift();
    if (next) next();
    else this.active -= 1;
  }
}

function isLoopback(address: string): boolean {
  const lower = address.toLowerCase();
  return lower === "::1" || lower.startsWith("127.") || lower.startsWith("::ffff:127.");
}

/**
 * The key a pre-auth request is counted under: the socket peer, or "unknown" without one.
 * Only when AEION_TRUSTED_PROXY_HOPS > 0 and the peer is loopback (the local Next) is the
 * X-Forwarded-For entry written by the outermost trusted proxy used instead, if the header has it.
 */
export function clientKeyFor(headers: Headers, peerAddress: string | undefined): string {
  // Best-effort first line only: the invite cap, snapshot budget and hashing gate never depend on client identity.
  const peerKey = (peerAddress || "unknown").slice(0, MAX_KEY_LENGTH);
  if (trustedProxyHops === 0 || !peerAddress || !isLoopback(peerAddress)) return peerKey;
  const entries = (headers.get("x-forwarded-for") ?? "").split(",");
  if (entries.length < trustedProxyHops) return peerKey;
  const forwarded = entries[entries.length - trustedProxyHops]?.trim();
  return (forwarded || peerKey).slice(0, MAX_KEY_LENGTH);
}

export const clientLimits = {
  login: new FixedWindowLimiter(10, 60_000),
  register: new FixedWindowLimiter(5, 15 * 60_000),
  invite: new FixedWindowLimiter(5, 10 * 60_000),
};

export const loginBackoff = new LoginBackoff();

// Argon2id at 64 MiB per call: four at once bounds the memory hashing can take.
export const passwordHashGate = new ConcurrencyGate(4, 32);

/** Clears every window and backoff record, then sets the clock and proxy hops; test files share one process. */
export function resetAuthLimitsForTests(
  options: { clock?: () => number; trustedProxyHops?: number } = {},
): void {
  clock = options.clock ?? Date.now;
  trustedProxyHops = options.trustedProxyHops ?? readTrustedProxyHops(process.env.AEION_TRUSTED_PROXY_HOPS);
  clientLimits.login.clear();
  clientLimits.register.clear();
  clientLimits.invite.clear();
  loginBackoff.clear();
}
