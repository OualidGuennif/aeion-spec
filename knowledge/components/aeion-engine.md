---
type: Component
title: "aeion-spec engine"
description: "The Bun + Elysia backend: Argon2id + Invite authentication, AES-256-GCM credential vault, SQLite & in-memory repositories, AxiomSpec 0.3 compiler bridge, release sealing, and Builder API."
status: stable
sources:
  - resource: ../../app/serve
    title: "Combined startup script (Elysia :4171 + Next.js :4170)"
  - resource: ../../app/package.json
    title: "Bun monorepo workspaces"
  - resource: ../../app/packages/server/src/index.ts
    title: "Server bootstrap with 255s SSE idleTimeout"
  - resource: ../../app/packages/server/src/app.ts
    title: "Elysia REST, SSE, Vault, Tableau, Release Seal, and Builder API routes"
  - resource: ../../app/packages/server/src/auth/service.ts
    title: "Argon2id auth, CSRF double-submit protection, and volatile Invite Mode"
  - resource: ../../app/packages/server/src/auth/limits.ts
    title: "Pre-auth rate limits, per-email login backoff and the password hashing gate"
  - resource: ../../app/packages/server/src/http/body-policy.ts
    title: "Request body policy: JSON only, 1 MiB, applied before any session check"
  - resource: ../../app/packages/server/src/db/repository.ts
    title: "SQLite persistent and volatile in-memory repositories"
  - resource: ../../app/packages/server/src/vault/crypto.ts
    title: "HKDF-SHA256 + AES-256-GCM per-user DEK vault envelope encryption"
  - resource: ../../app/packages/server/src/axiom/compiler.ts
    title: "AxiomSpec 0.3 compiler & release-diff bridge"
  - resource: ../../app/packages/server/src/observability/exporter.ts
    title: "8-section Observability markdown compiler and manifest builder"
  - resource: ../../app/axiom03/engine.py
    title: "Python vendored AxiomSpec 0.3 G01-G14 validator & Ed25519 approval engine"
  - resource: ../../app/packages/server/src/relay/context-relay.ts
    title: "Context relay and LiteLLM bridge lifecycle"
  - resource: ../../app/packages/server/src/relay/litellm_bridge.py
    title: "LiteLLM bridge process"
  - resource: ../../app/packages/server/test/platform.test.ts
    title: "Bun vault, auth, invite, OpenShell, E2E release seal, and relay tests"
  - resource: ../../app/packages/server/test/review-fixes.test.ts
    title: "Review fixes: fail-closed review, card gates, seal, slug and vault purpose tests"
  - resource: ../../app/packages/server/test/rate-limits.test.ts
    title: "Pre-auth limits, body policy, invite cap, login backoff, hashing gate, upload deadline and snapshot budget tests"
  - resource: ../../app/tests/test_platform_python.py
    title: "Python quarantine & AxiomSpec 0.3 contract tests"
---

# aeion-spec engine

## Intent

Deliver a multi-tenant capable, local-first zero-trust API powering the Æion Spec platform: registered users
get encrypted key vaults, multi-project management, and cumulative release histories, while Invite Mode
users work purely in volatile `:memory:` SQLite with zero disk artifacts. Exports immutable sealed
specifications via `/api/v1/builder/*` for builder agents (`aeion-observability`).

## Data sources

Runtime configuration from environment (`AEION_DATA`, `AEION_HOST`, `AEION_PORT`, `AEION_LLM`,
`AEION_PERSISTENT_DB`, `AEION_RELAY_PORT`, `AEION_BRIDGE_PORT`, `AEION_TRUSTED_PROXY_HOPS`) and quarantined project snapshots from
`app/openshell/quarantine.py`.

## Inputs

Typed JSON and multipart upload payloads via Elysia (`X-Aeion: 1`, HTTP-only session cookie, CSRF token,
or scoped `Authorization: Bearer` tokens for `/api/v1/builder/*`). Archive uploads reject payloads over
`100 MiB`.

## Outputs

SQLite state in `app/.aeion/` (or pure `:memory:` in Invite Mode), validated `axiomspec/0.3` snapshots,
HMAC-SHA256 release digests, and 8-section Observability feature manifests (`<= 12,000 B`).

## Invariants

- Auth uses Argon2id hashes (`Bun.password`) and CSRF-guarded HttpOnly cookies; Invite Mode wipes all
  in-memory projects, vault secrets, and interviews cleanly on logout or TTL expiry.
- The pre-auth endpoints are bounded. Per client key (best effort): login 10/min, register 5 per
  15 min, invite 5 per 10 min, counted in an `onRequest` hook on the exact path (a trailing slash
  included) before the body is parsed or validated, so a request with an invalid body counts too. At
  most 50 invite workspaces live at once. Every Argon2id hash or verify runs through one gate
  (4 at once, 32 queued). Login attempts are reserved per client key and submitted email, known or
  not, before any hashing: after 5 consecutive failures that pair is locked for 1 min,
  doubling up to 15 min; attempts in flight count against those left, only a wrong password counts, a
  lock is never extended while active, and a success clears the record. Each refusal is a 429 with
  `Retry-After`, and every limiter map holds at most 10,000 keys. The hard bounds (invite cap, hashing
  gate, invite import gate, invite upload body deadline, snapshot budget) do not depend on client
  identity; the import gate, the 120 s body deadline (408) and the budget are owned by
  [OpenShell](openshell.md).
- Every route's body goes through one policy (`http/body-policy.ts`), run in Elysia's parse step,
  before the handler checks the session and before the schema is validated: a body must be
  `application/json` (415 otherwise, cancelled unread) and at most 1 MiB (`MAX_JSON_BODY_BYTES`; 413,
  refused unread when its declared length is over, otherwise cancelled at the first chunk past it).
  The largest body a client sends, an interview turn or a card update with its decision answers, is
  tens of KiB. A request without a body, with an empty one, or whose body has no content type (that
  body is never read, as before) parses to no body, and a route that needs one answers 422. The
  archive upload is the one route that reads its own body, within its own bounds (see
  [OpenShell](openshell.md)).
- The client key is the socket peer. `AEION_TRUSTED_PROXY_HOPS` (a non-negative integer, default 0;
  anything invalid is 0) counts the reverse proxies in front of Next that append to `X-Forwarded-For`;
  Next itself never appends. Only when it is above 0 and the peer is loopback is the entry at
  `length - hops` (written by the outermost trusted proxy) used instead; a shorter header falls back to
  the peer. With the default 0, every request through the local Next shares one bucket per endpoint
  (fail closed), and the API logs one warning line at startup saying so (an invalid value is named
  as ignored); a deployment behind one reverse proxy that appends to `X-Forwarded-For` sets
  `AEION_TRUSTED_PROXY_HOPS=1`.
- Vault secrets are wrapped with per-user DEKs via AES-256-GCM + HKDF-SHA256 + AAD binding (`userId`,
  `keyId`, `purpose`, `provider`) and buffer zeroization; a GCM tag must be the full 16 bytes.
- Every sealed release compiles cumulatively across prior sealed releases while allowing active Kanban
  sheets to clean validated cards after release sign-off.
- No plaintext API key or GitHub token is returned in any HTTP response or error message.
- The API listens with `reusePort: false` (Elysia shares the port by default): a second instance on a
  taken port fails instead of silently splitting requests with a stale one. It refuses a request body
  over 106 MiB itself (`maxRequestBodySize`); the web proxy forwards at most 105 MiB on every route.
- Elysia's own errors keep their codes (404, 422, 400); only programming errors become 500. A card that
  is archived or belongs to a sealed release is refused with 409, and so is a review request before both
  the swarm and the owner are satisfied; editing a card or withdrawing the owner's satisfaction demotes a
  passed review back to the interview.
- A card is refused with 409 while an interview turn, a review or a move runs on it, so a write cannot
  be overwritten when that run saves; a seal waits for every card of the sheet to be idle, and the
  sheet's header cannot be renamed while it is being sealed.
- A seal needs a version greater than the last sealed one and runs in one transaction with its
  optional release notes; the store seals only a sheet that is still active, so two seals of one sheet
  leave one sealed release and one active sheet. A failed GitHub ingest deletes the half-created project.
- `/api/health` reports the version from the repository's `VERSION` file.
- A slug is unique per owner; the default Model Mixer picks providers the owner holds a key for; a vault
  key of another purpose or provider is refused for a role; for OpenCode Go keys, the relay discovers the
  account's enabled `/v1/models` list and heals disabled role assignments. `exporter.ts` renders bounded
  settled `DEC-*` answers inline under `Decision Status`, and card create/patch refuses invalid `write_paths`
  (leading `/`, `..`, `\`, or blank entries) with 400 while also allowing settled `decisionAnswers` updates.
- `POST /api/projects/:projectId/cards/:cardId/review/stream` streams progress phases (with client-disconnect
  safety and 20 s keepalives) and runs the same dual-satisfaction, in-flight lock, and failure column rollback
  guards as `POST /move` (`automated_review`) and `POST /review`. Direct `PATCH` rejects whitespace-only or
  unknown `decisionAnswers` before mutating the card.

## Determinism

Deterministic `featureCode` node ID assignment inside `axiom/compiler.ts` ensures repeatable AxiomSpec 0.3
compilation and accurate G14 incremental release diffs across sealed versions.

## Acceptance checks

- [ ] `(cd app && bun test packages/server/test)` passes (78 tests, including `review-fixes.test.ts`
  and `rate-limits.test.ts`).
- [ ] `.venv/bin/python -m unittest discover -s app/tests -v` passes Python quarantine & Axiom03 checks.

## Out of scope

Executing arbitrary builder code directly or mutating target product repositories from `aeion-spec`.
