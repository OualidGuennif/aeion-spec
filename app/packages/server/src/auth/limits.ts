// Spec: knowledge/components/aeion-engine.md
// Bounds on the endpoints a caller reaches before signing in: per-client request windows, a per-email
// login backoff and one concurrency gate for password hashing. State is in-process memory only, and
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
  lockedUntilMs: number;
  lastFailureMs: number;
}

// A record outlives its lock by the longest lock, so a guesser who waits out each lock still climbs the doubling.
function isStale(record: FailureRecord, nowMs: number): boolean {
  return nowMs - Math.max(record.lockedUntilMs, record.lastFailureMs) >= MAX_LOCK_MS;
}

/**
 * Consecutive failed logins per submitted email, whether or not an account exists.
 * After five, the email is locked for 1 min, doubling with each further failure up to 15 min;
 * `check` throws a 429 while locked and runs before any hashing; a success clears the record.
 */
export class LoginBackoff {
  private readonly records = new Map<string, FailureRecord>();
  private readonly maxKeys: number;

  constructor(maxKeys = MAX_TRACKED_KEYS) {
    this.maxKeys = maxKeys;
  }

  check(email: string): void {
    const now = clock();
    const record = this.records.get(emailKey(email));
    if (record && record.lockedUntilMs > now) {
      throw new TooManyRequestsError("Too many failed sign-in attempts; retry later.", secondsUntil(record.lockedUntilMs, now));
    }
  }

  recordFailure(email: string): void {
    const now = clock();
    const key = emailKey(email);
    const prior = this.records.get(key);
    // A stale record starts a fresh count, as if the email had never failed.
    const record = prior && !isStale(prior, now) ? prior : { failures: 0, lockedUntilMs: 0, lastFailureMs: now };
    record.failures += 1;
    record.lastFailureMs = now;
    if (record.failures >= LOCK_AFTER_FAILURES) {
      const lockMs = Math.min(FIRST_LOCK_MS * 2 ** (record.failures - LOCK_AFTER_FAILURES), MAX_LOCK_MS);
      record.lockedUntilMs = now + lockMs;
    }
    if (record !== prior) {
      this.records.delete(key);
      insertBounded(this.records, key, record, (r) => isStale(r, now), this.maxKeys);
    }
  }

  recordSuccess(email: string): void {
    this.records.delete(emailKey(email));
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

/**
 * The key a pre-auth request is counted under: the rightmost `x-forwarded-for` entry (the one the
 * nearest proxy wrote), else the socket peer, else "unknown".
 */
export function clientKeyFor(headers: Headers, peerAddress: string | undefined): string {
  // Best-effort first line only: the invite cap, snapshot budget and hashing gate never depend on client identity.
  const forwarded = headers.get("x-forwarded-for")?.split(",").at(-1)?.trim();
  return (forwarded || peerAddress || "unknown").slice(0, MAX_KEY_LENGTH);
}

export const clientLimits = {
  login: new FixedWindowLimiter(10, 60_000),
  register: new FixedWindowLimiter(5, 15 * 60_000),
  invite: new FixedWindowLimiter(5, 10 * 60_000),
};

export const loginBackoff = new LoginBackoff();

// Argon2id at 64 MiB per call: four at once bounds the memory hashing can take.
export const passwordHashGate = new ConcurrencyGate(4, 32);

/** Clears every window and backoff record and sets the clock; test files share one process. */
export function resetAuthLimitsForTests(nextClock: () => number = Date.now): void {
  clock = nextClock;
  clientLimits.login.clear();
  clientLimits.register.clear();
  clientLimits.invite.clear();
  loginBackoff.clear();
}
