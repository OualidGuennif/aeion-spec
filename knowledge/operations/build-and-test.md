---
type: Runbook
title: "Build and test"
description: "Every gate of this repository, where to run it, and the language servers."
status: stable
review_after: 2027-01-29
generated:
  by: aeion-template/1.0
  at: 2026-12-14
sources:
  - id: ci
    resource: ../../.github/workflows/ci.yml
    title: "CI"
  - resource: ../../app/requirements.lock
    title: "The hash-locked Python dependencies"
  - resource: ../../app/tests/test_dependency_lock.py
    title: "test_dependency_lock.py, which names this doc as its spec"
  - id: lsp
    resource: ../../tools/claude-plugins/native-lsp/.lsp.json
    title: "Language-server registrations"
  - resource: ../../.claude/hooks/after-edit.py
    title: "after-edit.py, which names this doc as its spec"
  - resource: ../../.claude/hooks/project_files.py
    title: "project_files.py, which names this doc as its spec"
  - resource: ../../.claude/hooks/session-start.py
    title: "session-start.py, which names this doc as its spec"
  - resource: ../../.claude/hooks/sign-off.py
    title: "sign-off.py, which names this doc as its spec"
  - resource: ../../tools/aeion-settings
    title: "aeion-settings sign-off, the factory receipt check"
  - resource: ../../tools/claude-plugins/deno-lsp/scripts/deno-lsp
    title: "deno-lsp, which names this doc as its spec"
  - resource: ../../tools/claude-plugins/native-lsp/scripts/jdtls-launch
    title: "jdtls-launch, which names this doc as its spec"
  - resource: ../../tools/claude-plugins/native-lsp/scripts/tsc-lsp
    title: "tsc-lsp, which names this doc as its spec"
  - resource: ../../tools/template-tests
    title: "template-tests, which names this doc as its spec"
  - resource: ../../tools/git-hooks/pre-commit
    title: "pre-commit, which names this doc as its spec"
  - resource: ../../tools/knowledge/orphans
    title: "orphans, which names this doc as its spec"
  - resource: ../../tools/knowledge/stale
    title: "stale, which names this doc as its spec"
---

# Build and test

CI action revisions are pinned to upstream commit SHAs; review upstream changes before updating them.

| Layer | Gate | From |
| --- | --- | --- |
| Knowledge | `tools/knowledge/knowledge-check` | the root |
| Knowledge freshness | `tools/knowledge/stale`: a `review_after` date that has passed | the root |
| Knowledge reachability | `tools/knowledge/orphans`: a document nothing links | the root |
| Docs and code links | `tools/knowledge/doc-links` (`--diff origin/develop` before a push) | the root |
| Comments, file size, caps | `tools/repo-health/repo-health` | the root |
| Cryptography in a change | `tools/security/crypto-check --diff BASE`: a forbidden algorithm, or a compatibility-only one without its ADR ([crypto policy](../policies/crypto.md); skill `security-scan`) | the root, in git |
| The template's own test suites (hooks, tools, evals, push gate, release, context, the crypto check, the owner's settings, packs, adapters including the OpenCode, Pi and dsh plugins and the Pi RPC bridge, connector drift, the tag-pinned desktop install, loops) | `tools/template-tests` (each suite also runs alone; the script lists them) | root; Node 18+ for the three JavaScript adapter suites, reported NOT RUN without it |
| Connector copies | `tools/agents/adapter-check` (`--root` for a project that adopted the template) | the root |
| Application (CI job `app-tests`) | `bun install --frozen-lockfile && bun run typecheck && bun --cwd packages/web build`, then `bun test packages/server/test`; Python contracts with `.venv/bin/python -m unittest discover -s app/tests` | `app/` for the Bun steps, the root for Python; Bun 1.4.4 and a `.venv` installed from the hash-locked `app/requirements.lock` ([Python dependency lock](#python-dependency-lock)) |

`stale` and `orphans` reject a missing root or `knowledge/` directory with a nonzero exit;
`orphans` also requires `knowledge/index.md`. An absent tree is not a successful empty check.
A valid knowledge directory with no dated documents still passes `stale`.

The pre-commit (`git config core.hooksPath tools/git-hooks`) runs `knowledge-check`, `doc-links`,
and `repo-health`. The pre-push refuses a push of `develop` without a recorded `Review: OK`
and any direct push to `main`. CI runs those three checks, `template-tests` and security scans on pushes to `main` or `develop` and pull requests targeting either; the
Semgrep container is pinned by digest like the actions.
`stale` and `orphans` remain manual checks; CI exercises their fixtures through `template-tests`.
The suites do not depend on the caller's environment. The hook suite clears every `AEION_` variable it
inherits and sets each test's profile itself; `template-tests` runs it with `AEION_PROFILE=factory`
exported, as an agent runner starts it. The adapter suite keeps the hooks' per-session files in a
temporary folder of its own per run, so another user's files in a shared `/tmp` cannot refuse them.

The session start also names the doc gate's mode and framework mode, and, when the code carries
`@req` IDs but no framework address is set, how the owner connects it
([framework mode](../components/framework-mode.md)).

Many people run Æion Template in a plain folder, without git. The link and health checks, the context
fingerprint, the session-start summary and its `@req` search then walk the files on disk (skipping `.git`, `.aeion`,
dependencies, caches, the root's build output such as `dist/` or `target/`, and desktop files such as
`.DS_Store`; `.claude/hooks/project_files.py`). Each folder's `.gitignore` applies to it and below for
its simple rules (a name or glob, optionally ending in `/`); negations and paths with a slash are not
read, so what they would hide stays listed. Git counts only when its top level is the project
root: a folder nested in another repository, even a monorepo subfolder that repository tracks, is plain,
and the Stop sign-off reminder, which compares branches, stays silent there. Every harness hook command
falls back from `git rev-parse --show-toplevel` to the current folder. A repository before its first commit
has no `HEAD`, so the context fingerprint is its files alone, as in a plain folder. Only `doc-links --diff`,
which compares commits, needs git. A folder whose `.git` git cannot read is a broken repository and fails, as does a
missing comparison base; a valid empty change set remains successful and an unavailable check is
never reported as clean.

Header traceability is extension-independent and bounded; see the discovery scope in
[specs-first](../policies/specs-first.md). The Stop reminder preserves spaces/Unicode in edited
paths and reports an unavailable link check once; unreadable input or a session id shaped like a
path has nothing recorded and passes. It also says once when the session changed interface files
(the suffixes in `project_files.py`, which `knowledge-check` shares): the rendered-page evidence of
the [UI policy](../policies/ui-ux.md) is the agent's to produce, and no hook can judge it. The path guard and after-edit also cover MultiEdit and
NotebookEdit (`notebook_path`). `repo-health --json` exposes its source suffix
set and selected file count; its caps are not language-aware lint or security coverage.

Policy hooks require Claude Code 2.1.295+ for `onFailure: block`; the Bash/path guard and the [doc gate](../components/doc-gate.md) command timeout is three
seconds (context hooks use five; native adapter hooks use fifteen). Independently, the after-edit hook limits each checker to two seconds for fast feedback.
Nonzero exits, missing executables and timeouts produce exit 2 and at most 15 lines
of diagnostics. Direct script tests do not qualify live harness dispatch or runtime isolation.
After-edit checks require macOS, Linux or WSL: a timed-out check's process group is terminated
before capture pipes are drained, so ordinary descendants do not keep working after the timeout.

The same hook suite tests [bounded intake](../policies/bounded-intake.md), including file/range
thresholds, misleading limiters and preserved native edit/range fields. SessionStart adds two
short intake instructions and the flow mode within its existing 25-line cap. In the team flow it
names git hooks that are off (`core.hooksPath` not `tools/git-hooks`) and team work on `main`; past
six changed paths or listed tasks it lists five and says how many more. It lists the moving tasks and
counts the `WAITING-OWNER` and `BACKLOG` ones with the date the oldest was last changed. An entry's
date is its heading line's last commit (`git blame`), and one unchanged for 30 days shows that date.
It also removes unfilled handover skeletons older than seven days and says when this session's
handover is behind ([context safety](context-safety.md)); the Stop sign-off says so once too.

The flow mode is a per-clone Git setting, read from the repository's local config only
(`git config --local`; includes and the global config do not count). Local mode is the default
(unset, or any value but `team`): commits stay local, the Stop sign-off reminder is silent in the
default `human` profile, pre-push lets the user's push through, and the safety guards (secrets, Git
hook and force-push bypasses, large dumps) stay on. `git config aeion.mode team` turns on the team
flow: it works on `develop`, records a review before each push of it and reaches `main` only through
a reviewed release pull request with green CI. `git config --unset aeion.mode` returns to local mode.

In the `factory` execution profile (`tools/aeion-settings --profile factory` or `AEION_PROFILE=factory`),
the Stop sign-off hook runs headlessly on any active git branch without requiring `aeion.mode team`,
skips human-only `work/current.md`, `CHANGELOG.md` and interactive browser prompts, still enforces
stale-handover, `doc-links` and new top-level folder checks, and writes each session's own
machine-readable JSON receipt to `.aeion/sign-off/<session>.json` (including `session`,
`ui_files_changed`, `status`, `checked_at`, UTC, for humans only, `run`, the id of the run that
wrote it, and every input of its verdict,
from `aeion_settings.sign_off_inputs()`: `head`, the commit `git rev-parse HEAD` named; `state`,
`aeion_settings.work_state()`, a digest of the tracked changes against HEAD and of every untracked,
non-ignored file by path and content, leaving out `.aeion/`, read through a copy of the index that
keeps its mtime so git's racy-entry check still applies; `edited`, a digest of this session's
sorted edited-files log, whose path `aeion_settings.edited_log()` builds and the edit hooks write;
`base`, the merge-base with the first of `origin/develop`, `develop`, `origin/main`, `main` that
exists, always resolved in this profile). The factory sign-off examines every file changed since that
base (committed since the merge-base, staged, unstaged and untracked, leaving out `.aeion/`), whether
an edit hook logged it or a shell command, a generator or a script wrote it: the receipt's
`edited_code` lists the code files examined and `ui_files_changed` the interface files among them,
changed by any means, and it runs `doc-links --worktree` whenever anything changed, docs alone included,
keeping every `RULE` line it prints (L1 to L4, about any path), because CI fails on any: an unchanged doc
whose source the change deleted, or an L4 the change introduced, is a finding. With `--worktree`,
`doc-links` compares the tree a commit would take with the merge base: the index when something is
staged, otherwise the tree `git add -A` would stage, built in a copy of the index; with
something staged the partly staged check below makes the two the same. So the `RULE` lines it prints are the ones
CI's `doc-links --diff` prints once that tree is committed: a doc reverted after its commit is an L3
here as in CI ([specs first](../policies/specs-first.md)). It reads the `Spec:` headers of untracked,
non-ignored files too, so a new file's broken header fails before it is added. The checks read the working tree but a commit takes the index, so when
something is staged (`git write-tree` of the index differs from HEAD's tree), the index tree is
compared with the working tree's, written by `git add -A` over the whole tree into a temporary copy
of the index (never an ignored file, the real index and the working tree untouched; git refuses a
pathspec that names the ignored `.aeion/`, so the diff leaves it out): each path
`git diff --no-renames` names between them (an edit made after staging, a doc removed from the index
but left untracked, a staged rename whose old path is back, a staged file deleted since, a mode
change) is a partly staged finding that says to stage it fully or unstage it. With nothing staged the
checked tree is what a later `git add -A` takes, so there is no such finding; a git call that fails is
the listing finding below. That set is a function of
`base`, `head` and `state`, so a receipt goes stale whenever it changes. The human team-flow reminder
still looks only at the files this session's edit hooks logged, and keeps only the L1 to L3 lines
about them. Only a session id of 1 to 100 letters, digits, `_` or `-` gets a receipt; any other
id, or none, gets none, and neither does the per-clone key a Devin, Droid or Antigravity session
falls back to without a native session id (Antigravity's `conversationId`) or a session nonce
(`aeion_settings.unbound_session()`, [compatibility](agent-compatibility.md)): every such session
shares it, so its sign-off is the finding `... is shared by every session of this clone`, never a
pass. Each run first writes a fresh random id to the
session's run marker, `aeion_settings.sign_off_run()`, `claude-signoff-run-<session>` in the temp
folder beside the edited-files log and outside `.aeion/sign-off/`, and records that id in its
receipt; a marker it cannot write is a finding (`this check cannot be recorded`). The hook then
removes the session's receipt before any check runs, and again if its write fails (saying so in one stderr line), so a failed check or write
never leaves an older pass standing; a receipt it cannot remove is a finding (`the previous receipt
could not be removed; this check cannot be recorded`), and one that survives no longer names the
latest run, so it is never current. If the marker and the receipt both fail in one run, the older
receipt reads as current while all its inputs are unchanged, and that run still blocks the stop and
names the failure. An edited-files log it cannot read is a finding too. A base is required, always
in the factory profile and in human team mode when the session edited files: no base ref, or a `git merge-base` that fails or prints nothing (an orphan branch,
a shallow clone without the common commit), is the finding `git could not name the base ...: fetch the
base branch or its history`, never an empty change; human team mode is told it once. A git listing
of the changes since that base that fails (its tree unreadable, as in a partial clone) is the finding
`git could not list the changes since the base ...`, never an empty change, and the checks that need
the whole list are skipped. Session start names the receipt, its check and the
on-demand run. The check is the one reader: `tools/aeion-settings sign-off <session> [--json]`,
read-only, exits 0 only when the receipt exists, names this session, says `pass`, its `run` equals
the run marker, and its `head`, `edited`, `base` and `state` equal the current ones; otherwise it
exits 1 with `missing`, `other session`, `needs_fix`, `stale: not the latest check` (the marker is
missing, unreadable or names another run), `stale: HEAD moved`, `stale: edited files changed`, `stale: base
moved` or `stale: tree changed`, `unbound session` for the shared per-clone key (whatever file it
names), and 2 for a malformed id, which it never reads. An idle session
cannot stand in for one that has findings, and no receipt vouches for a state that changed after it.

The Stop hook writes the receipt only as the session stops, too late for the agent to report it, so
`tools/aeion-settings sign-off <session> --run [--json]` runs the same hook now, with a synthesized
Stop event carrying `"on_demand": true`: the hook writes the receipt exactly as at a stop, prints
every finding (`finding: ...`, or a `findings` list in JSON) instead of blocking, and marks none as
seen, so the real Stop still blocks once on them. The command then prints the read-only check's
verdict and returns it, or 1 whenever this run reported a finding (a hook that could not run or
failed is one), even if the receipt reads current. It writes only ignored `.aeion/` state, never the owner's settings, and the guards
allow it. In the human profile it refuses with exit 2 and one line, and writes nothing; the hook
itself exits 0 on an `on_demand` event outside the factory, checking and marking nothing. `factory-run`
and `goldfish-spec` run it, fix its findings until it exits 0, put its output in the report, then
stop; the Stop hook re-checks at the stop.

## Python dependency lock

`app/requirements.txt` holds the direct pins; `app/requirements.lock` holds every package they need,
transitive ones included, each at an exact version with the sha256 of every file PyPI lists. CI and the README
install the lock in hash mode, wheels only, into a fresh venv:

```bash
python3 -m venv --clear .venv && .venv/bin/pip install --require-hashes --only-binary=:all: -r app/requirements.lock
```

`--clear` matters: `--require-hashes` skips a package that is already installed, so a reused venv would go
unverified. After a change to `app/requirements.txt`, regenerate the lock from the root with uv:

```bash
uv pip compile app/requirements.txt --universal --python-version 3.11 --generate-hashes --only-binary :all: --emit-build-options --exclude-newer YYYY-MM-DDT00:00:00Z -o app/requirements.lock
```

`--exclude-newer` is the day of the regeneration minus 14 days, so every locked file has been public for
at least two weeks. Commit both files together: `app/tests/test_dependency_lock.py` fails when they
disagree, when an entry lacks a hash, when a workflow's pip step names a package or skips the hashed
lock, or when this doc or the README shows a pip command without `--require-hashes`.

## Language servers

`tools/claude-plugins/` is a local marketplace with `native-lsp`: TypeScript 7 (`tsc --lsp
--stdio`, the project's own compiler), Deno (`deno lsp`) and Java (Eclipse JDT LS on the project's
JDK, data outside the repository). One server per file extension: enable only those you use.

```bash
claude plugin marketplace add ./tools/claude-plugins --scope project
claude plugin install native-lsp@aeion-local --scope project
```

Check: an `initialize` answer, a definition and references through the `LSP` tool, a deliberate
type error reported then cleared, and the same after a fresh session. Roll back with
`claude plugin uninstall native-lsp@aeion-local --scope project`.

Agent-specific setup and qualification: [compatibility](agent-compatibility.md). Integration pins
require Python 3.12+ excluding 3.14.1. `knowledge-check` also validates public root/setup docs.

## Passive pool checks

The native skills under `.agents/skills/` are checked by `tools/skills/lint`: `name` against its folder, a
description of at most 1024 characters that names its trigger, a body of at most 150 lines and no
duplicate name; `tools/skills/tests/test_lint.py` is in `tools/template-tests`.

`tools/template-tests` runs `tools/skills/tests/test_pool.py` and the real offline pool check
`python3 tools/skills/pool.py check`. They verify materialized files, support resources, license
restrictions, local-edit preservation and operation without third-party/lifecycle folders.
The root `skills/` data preserves upstream formatting; authored-source size/comment heuristics
exclude this identified pool and report the excluded count. Native code under `tools/skills/`
remains checked. This is not a security-scan exemption. Source refresh is an explicit maintenance
action; normal CI/search/integrity checks need no external source repository.
