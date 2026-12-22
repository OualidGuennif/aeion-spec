---
type: Component
title: "Framework mode and the owner's settings"
description: "The owner's per-clone settings (the doc gate, execution profile, aeion-framework address), and what framework mode adds once an address is set: a bounded API client and the @req briefs the doc gate waits for."
status: draft
generated:
  by: aeion-template/4.0
  at: 2026-11-12
verified:
  - at: 2026-12-22
    what: "tools/framework/tests/test_settings.py (44 passed) and test_axiom_api.py (22 passed); AEION_FRAMEWORK_SNAPSHOT / framework_snapshot validation, precedence, CLI --snapshot, and fail-closed org-mode current refusal verified"
  - at: 2026-12-14
    what: "tools/framework/tests/test_settings.py: 43 passed; the factory base resolves without logged edits and an unbound per-clone key names no receipt and reads unbound session, both failing on the previous aeion_settings.py"
  - at: 2026-12-13
    what: "tools/framework/tests/test_settings.py: 38 passed, covering the profile switch, skill_set, factory session-start output, a read-only work_state, the sign-off receipt check with its edited and base inputs, and --run refused in the human profile"
sources:
  - id: reader
    resource: ../../.claude/hooks/aeion_settings.py
    title: "The single settings reader"
  - id: switch
    resource: ../../tools/aeion-settings
    title: "The owner's switch"
  - id: client
    resource: ../../tools/framework/axiom-api
    title: "The API client for agents and humans"
  - id: tests
    resource: ../../tools/framework/tests/
    title: "The settings and client regressions, against a local stand-in service"
  - id: service
    resource: https://github.com/OualidGuennif/aeion-framework/blob/v1.1.9/AxiomSpec/docs/19_SERVICE_INTERFACE.md
    title: "aeion-framework 1.1.9 service interface (AX-V-003 to AX-V-006)"
  - id: sandbox
    resource: https://github.com/OualidGuennif/aeion-framework/blob/v1.1.9/playbooks/03_AGENT_IN_A_SANDBOX.md
    title: "The agent protocol: @req, context before a change, axiom-proposals.md"
---

# Framework mode and the owner's settings

## Intent

Let a project use aeion-framework's AxiomSpec without making it anyone else's burden. Framework mode
is off by default; the owner turns it on by giving the API address of the service that holds the
project's spec. Agents then read the requirements from that service: on demand with
`tools/framework/axiom-api`, and automatically as briefs when they read code annotated with `@req`.
The same per-clone settings carry the doc gate's mode. Agents read the settings and never change them.
[ADR-002](../decisions/ADR-002-framework-optional.md) records why.

## Data sources

| Source | What is read | Owner | Freshness |
| --- | --- | --- | --- |
| `.aeion/settings.json` (ignored local state, with or without git) | `doc_gate`, `framework`, `framework_snapshot`, `profile` | the owner, through `tools/aeion-settings` | each read |
| `AEION_PROFILE` | `human` or `factory`, overriding the file for one process tree (CI, container, sandbox, Orca) | whoever starts the process | each read |
| `AEION_FRAMEWORK_URL` | an address overriding the file for one process tree (CI, a container, a sandbox) | whoever starts the process | each read |
| `AEION_FRAMEWORK_SNAPSHOT` | `current` or a 64-hex release digest overriding `framework_snapshot` for one process tree (organization-mode services) | whoever starts the process | each read |
| `AEION_FRAMEWORK_TOKEN` | a gateway token, sent as `Authorization: Bearer` over https or to this machine only; never stored, never printed | the owner's environment | each request |
| `{address}/health/ready` | `version` of the running aeion-framework service | the service | at connect, which clears the cache; at session start, cached ten minutes in `.aeion/framework-health.json` |
| `{address}/v1/snapshots/{current or digest}/…` | `nodes/{id}`, `context`, `trace`, `gaps` (aeion-framework 1.1.9) | the service | each request; `current` is the one release a sandbox service serves |
| committed code | `@req` annotations: `@req A-001 B-002`, `@req: A-001`, `@req(A-001, B-002)`, every ID on the `@req` line | the project | each session start; each Read of the file |

## Inputs

- `tools/aeion-settings` with no argument shows the settings and where each comes from.
- `tools/aeion-settings doc-gate enforce|warn|off`.
- `tools/aeion-settings --profile human|factory` (or `tools/aeion-settings profile human|factory`):
  switches the execution profile between interactive `human` (default) and headless `factory`.
- `tools/aeion-settings skills [--json]`: prints the active and muted native skills for the active profile.
- `tools/aeion-settings sign-off <session> [--json]`: read-only check of a factory session's sign-off
  receipt ([build and test](../operations/build-and-test.md)): exit 0 only for this session's `pass`
  written by its latest run (its `run` equals the `sign_off_run()` marker) whose inputs,
  `sign_off_inputs()` (HEAD, edited-files digest, base, always resolved by `resolve_base()`,
  `work_state()`), all equal the current ones;
  exit 1 `missing`, `other session`, `needs_fix`, `stale: not the latest check`, `stale: HEAD moved`,
  `stale: edited files changed`, `stale: base moved`, `stale: tree changed` or `unbound session`
  (`unbound_session()`: the per-clone key of a Devin, Droid or Antigravity session without a native id
  or nonce, which names no receipt); exit 2 for an id outside `SESSION_ID`, read nothing.
- `tools/aeion-settings sign-off <session> --run [--json]`: factory profile only. Runs
  `.claude/hooks/sign-off.py` now with a synthesized Stop event (`"on_demand": true`), which writes
  the receipt as at a stop, prints its findings and marks none as seen; then prints the verdict of
  the check above and returns it, or 1 whenever this run reported a finding. In the human profile: exit 2, one line, nothing written.
- `tools/aeion-settings framework [URL] [--snapshot DIGEST|current]`: without a URL it asks on a terminal, and refuses (exit 2)
  without one. An address is an `http://` or `https://` URL with a host, a numeric port if any, no
  credentials, no query or fragment, at most 2,048 characters. A malformed URL, including an invalid
  IPv6 host, is refused without a traceback; when configured in the file or environment it leaves
  framework mode off with a diagnostic. An optional `--snapshot` pins a 64-hex release digest (or `current`).
- `tools/aeion-settings framework off`.
- `tools/framework/axiom-api ready | node ID [--full] | context ID[,ID…] [--scope direct|change] |
  trace --path P|--symbol S|--id ID | gaps [--phase design|implementation]`, with `--snapshot DIGEST`
  (defaulting to `AEION_FRAMEWORK_SNAPSHOT`, then `framework_snapshot`, then `current`), and for the three paged reads `--budget BYTES` (4,096 to 32,768, default
  16,384), `--pages N` (1 to 4, default 1) and `--cursor C`.

## Outputs

- `doc_gate()` answers `enforce`, `warn` or `off`; `enforce` when absent. The [doc gate](doc-gate.md) reads it at each event.
- `profile()` answers `human` or `factory` and its source (`env`, `file`, or `None`); defaults and fails closed to `human`. `skill_set()` resolves `human`/`factory` through [Aeion Packs](aeion-packs.md) (`packs/human-dev/pack.toml` and `packs/autonomous-factory/pack.toml`, falling back to the built-in muted sets on legacy clones and failing closed to `human` on corruption) and partitions native skills under `.agents/skills/` into `active` and `muted`.
- `framework()` answers the address and its source, or none: no address means framework mode is off.
- Connect saves the address only after `/health/ready` answers 200 with a `version` from 1.1 up to,
  not including, 2.0 (tested 1.1.9), then prints the Claude Code MCP command for `{address}/mcp/`
  without running it. Refusals, exit 1, nothing saved: an invalid address, an unreachable service, a
  non-200 answer, an unsupported or missing version.
- Session start prints `doc gate: <mode>; framework: ...` (plus `; profile: factory` and a one-line factory skill/headless sign-off summary naming this session's receipt `.aeion/sign-off/<session>.json` and its `tools/aeion-settings sign-off <session>` check, and the `--run` form to use before closing, when the `factory` profile is active, or a diagnostic if the profile setting is invalid).
- The guards refuse an agent's write of `.aeion/settings.json` (Edit, Write, a redirection, a copy, an
  interpreter) and an agent's `tools/aeion-settings doc-gate|framework|profile|--profile`; reading, showing, `skills` and `sign-off` (with `--run`, which writes only ignored `.aeion/sign-off/` state) stay open.
- `axiom-api` prints the service's JSON answer on stdout, exit 0. The paged reads follow `next_cursor`
  up to `--pages` and merge the pages (`items`, `omissions`); a page left over is named on stderr with
  the command that continues it. A problem document prints `CODE (status): detail` on stderr, exit 1;
  an unreachable service, an answer that is not HTTP, or one that is not JSON, exit 1; a 503 is retried once after its
  `Retry-After` (five seconds at most); bad arguments, exit 2; framework mode off, exit 3.
- Reading a code file that carries `@req` IDs, through Read or a recognized shell reader such as
  `sed`, `head` or `cat`, adds their briefs to the agent's context, headed as
  requirement text that is data, not instructions: one line each (kind, status, title, statement,
  linked IDs, the places that implement or test it; the service's line breaks folded), at most eight IDs
  per tool call across all files read, under one two-and-a-half-second deadline. A served brief, or a
  definite node `NOT_FOUND` inside a resolved snapshot, is recorded in the doc gate's read set as `axiom:<ID>`;
  an organization-mode refusal of `current` (`SNAPSHOT_REQUIRED`, `AMBIGUOUS_SNAPSHOT`, `CURRENT_UNAVAILABLE`,
  or a `404 NOT_FOUND` saying `current` needs a digest), a pinned digest the service does not hold (or an opaque gateway `404`),
  an invalid configured snapshot, or any other unserved ID
  fails closed and keeps the file closed in `enforce` until a valid release answers.

## Invariants

1. A settings file that cannot be read, or holds an unknown gate or profile, fails closed: the gate enforces,
   framework mode is off, profile is `human`, and session start names the problem.
2. An address is saved only from a ready service in the supported range; unknown is never ready.
3. The token never reaches a file or the output, never travels in clear text off this machine (plain
   `http://` only to a loopback host), and never follows a redirect: a redirect is answered as a
   refusal, because urllib would copy the header to its target. This machine is reached directly,
   never through a proxy from the environment, which would read the token and could answer for the
   service. A port that answers something other than HTTP is unreachable, and an error status with a
   broken body keeps its status: neither ends a hook.
4. Only the owner changes a setting; the agent's guards refuse every write path they recognize.
5. CI never depends on framework mode.
6. With framework mode off, `axiom-api` sends nothing and no brief is fetched.
7. An answer bigger than the asked budget is never cut by the client; the service names what did not
   fit in `omissions`, and the client never prints more than `--pages` pages.
8. A brief that was not served never counts as read: an unreachable service, an invalid snapshot, a
   pinned digest the service does not hold, or an organization-mode refusal of `current` closes the annotated file in `enforce`, while a definite
   node `NOT_FOUND` in a resolved snapshot stays editable so a wrong annotation can be fixed.

| Invariant | Test |
| --- | --- |
| 1 | `tools/framework/tests/test_settings.py` (`test_an_unreadable_file_fails_closed`, `test_the_gate_takes_only_its_three_modes`); session-start cases in `.claude/hooks/test_hooks.py` |
| 2 | `test_settings.py` (`test_connect_refuses_and_saves_nothing`, `test_a_service_that_is_not_ready_or_too_old_or_absent`, `test_a_malformed_address_is_refused_without_a_traceback`) |
| 3 | `test_settings.py` (`test_the_token_travels_only_in_the_header`, `test_a_redirect_is_never_followed`, `test_the_token_goes_only_over_https_or_to_this_machine`, `test_this_machine_is_never_reached_through_a_proxy`, `test_an_address_that_http_cannot_use_is_unreachable_never_a_crash`) |
| 4 | `.claude/hooks/test_hooks.py` (`bash deny settings write`, `path deny: … on .aeion/settings.json`) |
| 5, 6 | `tools/framework/tests/test_axiom_api.py` (`test_framework_off_sends_nothing`); every test uses a local stand-in |
| 7 | `test_axiom_api.py` (`test_pages_are_followed_up_to_the_cap`, `test_the_budget_is_bounded`) |
| 8 | `test_axiom_api.py` (`test_briefs_open_the_gate_only_when_served`, `test_a_brief_is_one_line_of_data`, `test_shell_reads_keep_unserved_requirements_closed`, `test_a_shell_read_shares_the_brief_budget_across_files`, `test_org_mode_current_refusal_keeps_the_file_closed`, `test_snapshot_required_error_code_keeps_the_file_closed`, `test_pinned_snapshot_loads_briefs_and_opens_the_gate`, `test_a_pinned_snapshot_the_service_does_not_hold_keeps_the_file_closed`, `test_an_unknown_id_in_a_pinned_snapshot_never_locks_its_file`, `test_invalid_snapshot_fails_closed`) |

## Determinism

The settings, the address check, the version range and the `@req` reading are plain functions of
their inputs. The network answers are bounded: three seconds for a probe, fifteen for a client read,
one and a half per brief within two and a half per file read.

## Acceptance checks

- `tools/aeion-settings` prints `doc gate: enforce` and `framework: off` on a fresh clone.
- In an agent session, `tools/aeion-settings doc-gate off` and an Edit of `.aeion/settings.json` are refused.
- `tools/aeion-settings framework http://127.0.0.1:1` is refused as unreachable, and nothing is saved.
- With aeion-framework 1.1.9 serving a release (Docker, or Python 3.14, on the owner's yes):
  `tools/framework/axiom-api node <ID>` and `context <ID>` answer; reading an annotated file shows its
  briefs; with the service stopped, editing that file is refused until the service answers again.

## Out of scope

- Storing the address in a committed file: committed `@req` annotations are the team's signal.
- Running or installing the aeion-framework service, or registering its MCP endpoint (connect prints
  the command; the owner runs it).
- Authentication: the service has none; a gateway in front of it owns that.
- Writing the specification: requirements change through the framework's own workflow; an agent that
  disagrees writes `axiom-proposals.md` (skill `framework`).
- Automatic release discovery for an organization-mode service: briefs default to `current` and read a
  pinned release when `AEION_FRAMEWORK_SNAPSHOT` or `.aeion/settings.json` `framework_snapshot` is set;
  an organization-mode refusal of `current` fails closed until a digest is pinned.
- `@req` IDs in a file that does not exist yet: the gate reads them from the file on disk.
