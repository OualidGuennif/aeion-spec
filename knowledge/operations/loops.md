---
type: Runbook
title: "The loops"
description: "Inner, middle and outer loops: the orchestrator's jobs, their models, tools and schedules, and what keeps the outer loop read-only."
status: stable
review_after: 2027-01-29
generated:
  by: aeion-template/1.0
  at: 2026-10-20T00:00:00Z
sources:
  - resource: ../../tools/loops/process.py
    title: "process.py, which names this doc as its spec"
  - id: orchestrator
    resource: ../../loops/orchestrator.sh
    title: "The orchestrator"
  - id: protocol
    resource: ../../loops/issue-protocol.md
    title: "The issue protocol"
  - id: client
    resource: ../../loops/decisions-api/client.sh
    title: "The Decisions API client"
  - resource: ../../tools/loops/run
    title: "run, which names this doc as its spec"
  - resource: ../../.github/workflow-examples/pr-review.yml
    title: "pr-review.yml, which names this doc as its spec"
  - resource: ../../.claude/hooks/loop_rules.py
    title: "The loop rules of the Bash guard"
  - resource: ../../tech-watch/fetch-domains.txt
    title: "The domains the watch loop may fetch"
---

# The loops

`loops/orchestrator.sh <job>` runs one job headless (`claude -p`) with its prompt
(`loops/prompts/`), model and thinking level (`loops/model-routing.md`), tool allowlist and
permission mode. It reads only the loop settings of `env.local` (never the Decisions API secret)
and runs nothing while `LOOPS_ENABLED` is not `true`; `--dry-run` prints the settings.
Enabled jobs launch through `tools/context/run`: native compaction is fixed at 340k and the
checkpoint profile applies. Strict pre-request 390k admission remains unqualified. See
[context safety](context-safety.md). Dry-run still launches nothing.

| Job | Schedule | Writes |
| --- | --- | --- |
| `outer` | daily | issues only (production through `PROD_READ_COMMAND`, the only allowed production read) |
| `docs` | daily | issues only |
| `security` | weekly and before releases | issues only |
| `middle` | every 30 min on working hours | review comments only |
| `watch` | monthly | a `tech-watch/pending/` package; the orchestrator commits it and opens the pull request |
| `retro` | weekly | proposals under `.aeion/retro-proposals/`, which the owner reviews and moves |
| `inner --issue N` | on demand or after triage | the branch `task/issue-N` and a pull request into `develop` for one `agent-ready` issue |

Schedulers: `loops/schedules/crontab.example`, the launchd plist, or
`.github/workflows/outer-loop.yml` (off until the repository variable `OUTER_LOOP_ENABLED` is
`true`). Issues follow `loops/issue-protocol.md`. The Decisions API client
(`loops/decisions-api/client.sh`) refuses to run until `DECISION_API_ENABLED=true`.

## Bounds and read-only jobs

Defaults: `LOOP_MAX_TURNS=30`, `LOOP_TIMEOUT_SECONDS=900`; both must be positive integers.
The deadline, SIGINT and SIGTERM terminate the invocation's ordinary process group. `LOOP_MAX_BUDGET_USD` is an
additional optional API-billing cap, not a replacement for these limits on subscriptions.

Read-only jobs (`outer`, `docs`, `security`, `middle`, and in Bash `watch` and `retro`, whose
file writes are their package and their proposals) set `AEION_LOOP_READ_ONLY=1`. The shared Bash guard permits fixed checker/Git
read commands, `doc-links --for <path>`, plus issue/review operations, and refuses writer-capable
tools, shell composition and arbitrary Git flags. Their only write is finding/review text under the
ignored `.aeion/loop-bodies/`; `--body-file`/`-F` must name a regular file there as its own
word (an attached `-Fpath` is refused), so an injected
instruction cannot publish another local file. A configured production reader must be an exact, single trusted command;
put complex reads in the approved read-only script rather than interpolating shell pipelines.
Their `gh` takes no `--jq`/`-q`, `--template` or `--repo`/`-R`, so issue text cannot make a loop
print the environment or post to another repository.
Native sandbox/credentials remain separate boundaries; this is not a universal shell sandbox.
No loop deploys, restarts, migrates data or changes a setting: a finding that needs one becomes an
issue for the owner instead.

Every job exports `AEION_LOOP=<job>`, so the path guard keeps its file tools inside the project
(the retro may also read this project's transcripts under `~/.claude/projects/`), and the Bash
guard applies the loop rules of `.claude/hooks/loop_rules.py` to every git and gh call. Each loop
reads text it did not write, so these rules bound what that text could make it do:

- **git**: no `--output`, `--ext-diff`, `--no-index`, `--exec`, `--upload-pack` or
  `--receive-pack` (nor a unique prefix), no `format-patch -o`, no `rebase -x`, no `add -f`; push,
  fetch, pull and ls-remote go to `origin` only, never a URL or a path; no `clone`, `submodule`
  or `remote add/set-url/rename`.
- **gh**: no `gh api` and no `--repo`/`-R`; a published body (`issue create/comment/edit`,
  `pr create/comment/edit/review`) is a file under `.aeion/loop-bodies/`, given as its own word;
  a comment takes no inline body, editor, browser or `--edit-last`; a loop sets only
  `loop:outer`, `needs-owner`, `severity:medium` and `severity:low`, so `agent-ready` and
  `severity:high` stay a maintainer's; `gh run list` takes `--json` with
  `databaseId,workflowName,status,conclusion,event,createdAt` only, never a run title or branch
  name; no loop reads an issue's comments, and only `middle` and `retro` read a pull request's, in
  a `view` or a `list` (`--comments`, or `--json` with `comments`, `reviews` or `latestReviews`);
  a label is found in any cluster of short flags (`-dl`).
- **Reads**: `middle`, `outer`, `docs`, `security`, `watch` and the CI `review` read outside text
  and publish, so the path guard refuses their Read, Grep and Glob of `.aeion/` (except
  `loop-bodies/` and the review's `tmp/pr.diff`), `work/handovers/`, `*.sqlite*` and any path
  `git check-ignore` reports ignored; a git error refuses. A Glob pattern of theirs is absolute,
  goes through `..`, names one of those or holds a wildcard dot folder (`.*/**`): refused. The path
  guard runs on Glob in every session, so a loop's Glob stays inside the project too.

The writing jobs run in a worktree of their own under `.aeion/worktrees/`, launched through that
worktree's `tools/context/run` and removed on every exit, so the owner's checkout is never
touched and no job runs `fetch`, `switch` or `checkout`:

- `retro` runs read-only in a detached worktree with Read, Grep, Glob, `gh pr list`/`view` and a
  Write and Edit under `.aeion/retro-proposals/`, which the path guard also enforces. A skill or a
  hook rule it wrote would run in later sessions, so it writes proposals only; the orchestrator
  copies them to `.aeion/retro-proposals/<stamp>/` in the owner's checkout, where nothing loads
  them until the owner moves one. The prompt names this project's transcript folder.
- `watch` runs read-only on `task/tech-watch-<date>` from `origin/<base>`, with WebSearch,
  `WebFetch` limited to the domains of `tech-watch/fetch-domains.txt` (bare domains; anything else
  refuses the run), Write and Edit under `tech-watch/pending/` and its pull-request body in
  `.aeion/loop-bodies/watch-pr.md`, and no git write or gh. The orchestrator then refuses any change
  outside `tech-watch/pending/`, adds that folder (never `-f`), commits, pushes the branch to
  `origin` and opens the pull request.
- `inner` runs on `task/issue-N` from `origin/<base>` with exact commands: `git status`, `diff`
  (plain, `--staged`, `--stat`, `--check`, `origin/<base>...HEAD`), `log --oneline
  origin/<base>..HEAD`, `add -A`, `commit -m`, `push origin task/issue-N`; the checks
  (`INNER_TEST_COMMAND` from `env.local`, one plain command, default `tools/template-tests`, plus
  knowledge-check, doc-links and repo-health); `gh pr create/view/checks/diff/comment` and
  `gh issue comment`. Its code and tests still run, so the gate on what reaches it matters: below.

An enabled inner job reads exact issue labels before launching: absent `agent-ready` refuses;
`severity:high` selects opus/high unless an explicit model/thinking override wins. The issue text
stays its author's, so the job refuses an issue whose `author_association` is not `OWNER`, `MEMBER`
or `COLLABORATOR`. A loop runs with the owner's credentials, so the label counts only when the last
`labeled agent-ready` event of the issue's timeline comes from a `User` (never a bot) whose
collaborator permission is `admin`, `maintain` or `write`. The orchestrator then reads the title and
body and quotes them in the prompt; the agent has no issue or comment reader. A dry run never
fetches issue metadata and therefore cannot resolve issue severity.

Optional GitHub agent workflows use an explicit turn cap and a job deadline, and check out without
persisting the token (`persist-credentials: false`), so the agent's git holds no credential. The outer loop sets
`AEION_LOOP: outer`. They remain disabled until the owner configures them;
their live dispatch/account/plugin behavior is a separate qualification from local loop fixtures.

The pull-request review in GitHub is an example, `.github/workflow-examples/pr-review.yml`, which
GitHub does not run from there: an agent that holds a secret and reads text a pull request controls
is installed by a decision, never by default. To use it, copy it to `.github/workflows/`, add the
secret `CLAUDE_CODE_OAUTH_TOKEN` and set the repository variable `PR_REVIEW_IN_CI` to `true`. It
checks out the base branch, so the reviewer's skill, rules and hooks are not the pull request's;
a step saves the change as `.aeion/tmp/pr.diff`; the agent has `Read`, `Grep`, `Glob` and a
`Write` under `.aeion/loop-bodies/`, no Bash and no web tool; a last step posts the verdict file
when its first line is `Review: OK` or `Review: NOT OK`. It skips a fork's pull request and
authenticates with the workflow's own token, so it asks for no `id-token` permission. Two limits
remain: a person with write access can change the workflow in their own pull request, and nothing
cuts the runner's network. Its verdict is advice: CI and a human approval stay the merge gate.
No check parses the example and this repository never runs it: its first live run in a project,
with the pinned action's token input and tool surface, is that project's qualification.
