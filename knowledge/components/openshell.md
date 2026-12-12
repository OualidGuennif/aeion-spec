---
type: Component
title: "OpenShell quarantine"
description: "How Æion Spec takes in a project's source: archive and GitHub quarantine, secret scrubbing, read-only snapshots in RAM or on disk, and the bounded read API the agents use."
status: stable
sources:
  - id: openshell_quarantine
    resource: ../../app/openshell/quarantine.py
    title: "Zero-trust archive & GitHub quarantine scrubber"
  - id: openshell_sandbox
    resource: ../../app/openshell/sandbox.py
    title: "OpenShell & Docker runtime probe and read-only snapshot writer"
  - id: openshell_service
    resource: ../../app/packages/server/src/openshell/service.ts
    title: "Server-side OpenShell orchestration & sandbox read API"
  - id: python_tests
    resource: ../../app/tests/test_platform_python.py
    title: "Quarantine contract tests"
---

# OpenShell quarantine

## Intent

Let the agents read a project's code without ever running it, writing into it, or seeing its secrets.
Every source passes one quarantine and lands as a read-only, digested snapshot; the agents only reach
it through bounded list, slice and search calls.

## Data sources

| Source | What is read | Owner | Freshness |
| --- | --- | --- | --- |
| Uploaded archive | `.zip` or tarball bytes, at most 100 MiB | the project owner | once per upload |
| GitHub repository | a `--depth=1` clone without submodules or LFS, `.git` dropped | the project owner | once per ingest |
| Host runtime | `openshell status`, `docker info`, the `aeion-openshell-agent:local` image | the machine | probe cached 30 s |

## Inputs

`quarantine.py` and `sandbox.py` read one JSON object on stdin (`quarantine_archive`,
`quarantine_github`, `probe`, `materialize`) from `service.ts`. A private GitHub token is checked
against the repository first and reaches git only as an `http.extraheader` in the child environment.

## Outputs

A snapshot summary (`mode`, `networkMode: "none"`, byte and file counts, redactions, at most 100
rejected entries, a SHA-256 `rootDigest` over sorted paths and contents). Invite sessions keep the
files in RAM only; registered projects get read-only (`0444`) files under
`app/.aeion/openshell/workspaces/<projectId>/` and a `<projectId>.digest` beside them.

## Invariants

- Refused: archives over 100 MiB, over 250 MiB expanded, over a 25x ratio past 10 MiB, absolute or
  `..` paths, symlinks, non-regular files, and files over 2 MiB. A snapshot holds at most 15,000 files;
  a repository walk stops at the cap and says so once in the rejected entries.
- Version-control and dependency folders (`.git`, `node_modules`, `.venv`, `.next`, …) are skipped.
- `.env*`, `.pem`, `.key`, `.p12`, `.pfx` contents are replaced; Anthropic, OpenAI, GitHub and AWS
  keys and private-key blocks are redacted in every text file; binaries are dropped.
- A clone error never echoes the token; the clone runs with only `PATH` and git's no-prompt settings.
- Reads stay inside the project's workspace (`startsWith(base + "/")`, no symlinks), and an in-RAM
  path resolves own keys only.
- `mode` reports what the host offers (`openshell`, `docker-hardened` or `quarantine-readonly`); the
  server itself only reads the frozen snapshot and never executes its code.
- Logging out of an invite session or its expiry clears that session's snapshots, and an import that
  finishes after its invite session ended is refused instead of kept in RAM with no owner.
- A quarantine or sandbox helper that runs past 180 s is killed and the import fails.
- An invite import's result is capped at 40 MiB of JSON output. The helper gets the cap less 1 MiB
  for metadata as `maxOutputBytes`, counts each kept file's exact output bytes and stops with an error
  past it; the server reads at most 40 MiB of its stdout (and 1 MiB of stderr), and past that kills
  the helper and answers 413. Without `maxOutputBytes` (authenticated imports) the helper is
  unbounded as before.
- An invite import's helper also gets `maxMemoryBytes` (256 MiB): before any archive or clone work it
  sets `RLIMIT_DATA` to it, so the kernel refuses its allocations past the cap, and a `git clone`
  child inherits it. A value that is not a positive integer, or a cap that cannot be set, fails the
  run; a `MemoryError` ends in the usual `{"error": ...}` line with exit 1. Authenticated imports
  send `null`, no cap.
- A failed helper writes its error line on a line of its own, since a result cut short may already be
  on stdout. When a helper exits non-zero and its stdout does not parse, the server reads that last
  line's error, or else fails with a short `OpenShell helper failed (code)` message (400), never a
  JSON parse error or the raw output.
- The helper's metadata stays small: rejected entries are recorded only while fewer than 100 are held,
  each cut to 300 characters; a tar walk drops each member once read instead of caching them all and
  stops at the file cap; a zip whose end-of-central-directory record (classic or ZIP64) declares more
  than 15,000 entries is refused before the directory is loaded. A record that understates the
  directory is left to the memory cap.
- Invite imports run one at a time, with at most four waiting and one per invite session; any other
  is refused with 429, and the slot and the session mark are released however the import ends. The
  upload route takes the slot before it reads the body and holds it through validation, quarantine
  and keep; a GitHub import takes it itself, and the shared archive ingest never takes it.
- Every upload, invite or signed-in, reads its body through `readUploadFormWithin`, which passes it
  straight to the form parser and refuses, cancelling the body so nothing more is read:
  - anything but `multipart/form-data` with one valid boundary (RFC 2046: 1 to 70 characters from
    `0-9A-Za-z'()+_,-./:=?` and space, not ending in a space), with 415 (`Upload must be
    multipart/form-data.`) before any byte is read; the parser gets a header rebuilt from the checked
    boundary, never the client's own value, since it would also build fields from other form types;
  - more than 4 parts (`MAX_UPLOAD_FORM_PARTS`; the web client sends one, `archive`), with 400
    (`Upload form has too many fields; nothing was kept.`). The delimiters are counted as the body
    streams, one cut between two chunks once, and the read stops past 5 (4 openings and the close):
    an upper bound on the parts the parser would build, which it builds before the route looks. A
    `--boundary` counts when it starts a line (after LF, so CRLF too, or opening the body) or is
    followed by CR, LF, a space, a tab or `--`, past the close too: every delimiter RFC 2046 or a
    looser parser reads. One inside a part, a zip holding the boundary's bytes, is content and does
    not count, so a single-archive form is never refused for its archive's bytes;
  - more than 106 MiB, with 413, a bound that holds through `app.handle`, where
    `maxRequestBodySize` does not apply; and a body that is not valid multipart, with 400.
- An invite upload also reads its body, inside the slot, under one overall deadline of 120 s
  (`INVITE_UPLOAD_BODY_DEADLINE_MS`), so a body that keeps arriving slowly cannot hold the slot and
  every other invite import with it. Past the deadline the body is cancelled, the answer is 408
  (`Upload did not finish within 120 s; nothing was kept.`) and the slot is released; the project's
  previous snapshot and stored summary stay as they were. A signed-in upload holds no shared slot and
  has no deadline: no timer is set for it.
- The API bounds every request body at 106 MiB itself (`maxRequestBodySize`), since a streamed body
  through the web proxy carries no `content-length`; the proxy forwards at most 105 MiB.
- One invite import in flight holds at most: the body as the form parser buffers it (106 MiB, no
  second copy), the parsed file and its byte copy (100 MiB each), the helper (256 MiB), its stdout
  (40 MiB, briefly twice while joined), then the decoded text and the parsed files (80 MiB each,
  2 bytes per character): about 0.8 GiB before garbage collection.
- A queued upload's body is not buffered while it waits for the slot: Bun reads a body only as the
  handler reads it and holds the client back meanwhile (backpressure). Measured with Bun 1.4.4, a
  100 MiB upload to a handler that waits 5 s before reading raised the server's RSS by about 5 MiB
  during the wait, through `Bun.serve` and through an Elysia route alike, and by about 100 MiB only
  once parsed. The four waiting imports therefore add no body bytes to the bound above.
- All kept invite snapshots together stay within a 512 MiB budget, counted at their in-memory size.
  Bun decodes the helper's UTF-8 output to a 1-byte string only when all of it is ASCII; one other
  character, even a Latin-1 one, makes the whole text UTF-16, and every string parsed from it is then
  kept at 2 bytes per code unit, ASCII ones included. Measured with Bun 1.4.4: a 50 M-character ASCII
  value took 48.6 MiB parsed from an ASCII text and 96.7 MiB when the same text also held one `é` or
  `€`. So when the helper's decoded output has any non-ASCII character, every kept path and content
  of that result counts 2 bytes per UTF-16 code unit; otherwise each string counts 1 byte per
  character, or 2 per code unit if it has a character above U+00FF (JavaScriptCore stores a string
  as Latin-1 only when none is). Most real sources hold some non-ASCII text, so most results count
  double. User-visible sizes (summary fields, file listings) are unchanged. The budget is checked
  when a result is kept, net of the project's snapshot it replaces: a smaller
  re-import is kept even when the budget is nearly full, and a result past it is refused with 429,
  nothing is kept and the previous snapshot stays. A previous snapshot is never released ahead of
  time, so a failed import leaves the project's snapshot and stored summary as they were.
  Replacement, logout and expiry release the kept bytes. The budget bounds kept snapshots only: with
  the one import in flight (about 0.8 GiB) and nothing held for the queued ones, invite RAM stays
  within about 1.3 GiB in all.
- What a GitHub invite import handles under the 256 MiB memory cap: the shallow clone is not the limit.
  Measured with the invite payload, `aeion-spec` (4.7 MiB pack, 1,707 files, 2 s), `pallets/flask`
  (0.8 MiB, 236 files, 1 s), `rails/rails` (12.4 MiB, 5,050 files, 5 s), `django/django` (12.0 MiB,
  7,109 files, 5 s) and `facebook/react` (11.0 MiB, 7,324 files, 5 s) were kept, with a peak helper
  RSS of 26 to 80 MiB; `golang/go` (38.7 MiB pack, 16,795 files) and `microsoft/TypeScript`
  (39.6 MiB, 70,172 files) cloned within the cap (peak 68 and 97 MiB) and were then refused by the
  39 MiB output share. The output share is the working limit, at about 60 MB of checked-out source:
  django and react (61 MB each) already use 38.3 to 38.6 MiB of it. Larger sources need a signed-in
  import.

## Determinism

The same files give the same `rootDigest`: paths are hashed in sorted order with their scrubbed contents.

## Acceptance checks

- [ ] `.venv/bin/python -m unittest discover -s app/tests -v` passes the quarantine contract tests.
- [ ] `(cd app && bun test packages/server/test)` passes the OpenShell ingest and invite cleanup tests.

## Out of scope

Running, building or testing the ingested code; writing back to the source repository; isolating the
agents' own processes, which `aeion-agents.md` covers.
