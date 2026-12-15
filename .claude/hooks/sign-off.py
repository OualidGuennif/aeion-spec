#!/usr/bin/env python3
# Spec: knowledge/operations/build-and-test.md
"""Stop hook: before an agent stops, the docs its change touches are current (the sign-off).

Input: the Stop event on stdin. In the default human profile only the files this session edited
count (after-edit.py and tools/agents/hook.py record them), and it runs only in the team flow (git
config aeion.mode team) and checks covering docs (tools/knowledge/doc-links L3), work/current.md, CHANGELOG.md, new top-level
folders in AGENTS.md, interface-file browser evidence and stale handovers. In the factory profile
(AEION_PROFILE=factory or .aeion/settings.json profile="factory"), it runs headlessly on any git
branch without human-only work/current.md or CHANGELOG.md prompts, writes this session's own
machine-readable JSON receipt to .aeion/sign-off/<session>.json and blocks once only on verifiable
findings. The factory profile examines every file changed since the base (committed since the
merge-base, staged, unstaged, untracked), whether a hook logged it or a shell command, a generator or
a script wrote it, so it always needs the base. It keeps every doc-links RULE line, as CI fails on any.
When something is staged (the index tree differs from HEAD's), each path where the index tree differs
from the working tree's (git add -A in a temporary index, the diff leaving out .aeion/) is a partly staged
finding: a commit would take what was not checked. A
session on the per-clone key of a harness without a native session id or nonce
(aeion_settings.unbound_session) gets no receipt and a finding, never a pass. Each run first writes a fresh run id to the session's run marker in the temp folder
(aeion_settings.sign_off_run), then removes the receipt, and the receipt records that id and every input of
its verdict (HEAD, working-tree state, edited-files log, base), so a receipt left behind by a failed check or
write never reads as current (tools/aeion-settings sign-off). If the marker and the receipt both fail in one
run, the older receipt may still read as current; this run still blocks the stop and names the failure.
When files were edited, or always in the factory profile, and git cannot name the base, or a git
listing of the changes since it fails (its tree unreadable, as in a partial clone), that is a finding,
never an empty change. An event
with "on_demand": true is that command's run of these checks now: it prints the findings instead of
blocking and marks none as seen, so the real Stop still blocks once on them. Outside the factory profile
such an event checks nothing and exits 0, so it marks nothing as seen either.
"""
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".claude/hooks"))
from project_files import INTERFACE_SUFFIXES, git_active  # noqa: E402 - shared with the checks, beside this hook.
import handovers  # noqa: E402
import aeion_settings  # noqa: E402

DOC_PREFIXES = ("knowledge/", "work/", ".claude/", "tech-watch/")
# The change listings leave out the ignored .aeion/ state, as aeion_settings.work_state does for the receipt's tree.
SCOPE = ("--", ".", ":(exclude).aeion")


def remove_factory_report(report):
    """Remove this session's receipt; whether none is left. A missing receipt is never a pass."""
    try:
        (ROOT / report).unlink(missing_ok=True)
        return True
    except OSError:
        return False


def write_factory_report(report, payload):
    """Write this session's headless sign-off receipt atomically inside ignored .aeion/ state."""
    # An id that cannot name a file gets no receipt: a reader then finds none, which is never a pass.
    if report is None:
        return
    path = ROOT / report
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # A leftover temporary file never ends in .json, so it is never read as a receipt.
        handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-", suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except OSError as error:
        if temporary:
            Path(temporary).unlink(missing_ok=True)
        # The receipt is bound to the state it checked, so one that stays behind reads as stale, never current.
        left = "no receipt is left" if remove_factory_report(report) else "an older receipt may remain"
        print(f"sign-off: could not write {report} ({type(error).__name__}); {left}", file=sys.stderr)


def git(*args, env=None):
    return subprocess.run(["git", *args], cwd=ROOT, env=env, capture_output=True, text=True, check=False)


def listed(*args):
    """The set of NUL-separated names a git listing prints, or None when git cannot list them."""
    try:
        result = git(*args)
    except (OSError, subprocess.SubprocessError):
        return None
    return set(result.stdout.split("\0")) - {""} if result.returncode == 0 else None


LISTING_FAILED = ("git could not list the changes since the base: this check cannot run; "
                  "fetch the base branch or its history.")


def unstaged_in_commit():
    """The paths where a commit of the index would differ from the checked working tree, when something is staged;
    an empty set when nothing is; None when git cannot say. Both trees are written from copies of the real index,
    so neither the index nor the working tree changes (git write-tree would refresh the real index's cache tree)."""
    where = git("rev-parse", "--path-format=absolute", "--git-path", "index")
    head = git("rev-parse", "--verify", "-q", "HEAD^{tree}")
    if where.returncode or head.returncode:
        return None
    with tempfile.TemporaryDirectory(prefix="aeion-sign-off-") as scratch:
        trees = []
        for name in ("staged", "worktree"):
            index = Path(scratch) / name
            try:
                # copy2 keeps the index mtime, which git's racy-entry check compares with each file's.
                shutil.copy2(where.stdout.strip(), index)
            except FileNotFoundError:
                # No index yet: git reads an empty one, as a commit would.
                pass
            env = {**os.environ, "GIT_INDEX_FILE": str(index)}
            # git add -A stages what a later full add would take: tracked and untracked, never ignored files, and a
            # symlink as a link, never its target. Over the whole tree: git add refuses any pathspec, an exclude
            # one too, that names the ignored .aeion/; the diff below leaves .aeion/ out.
            if name == "worktree" and git("add", "-A", "--", ".", env=env).returncode:
                return None
            written = git("write-tree", env=env)
            if written.returncode:
                return None
            trees.append(written.stdout.strip())
            # Nothing staged: the checked tree is what a later git add -A takes, so there is nothing to compare.
            if trees[0] == head.stdout.strip():
                return set()
    staged, worktree = trees
    if staged == worktree:
        return set()
    return listed("diff", "--name-only", "--no-renames", "-z", staged, worktree, *SCOPE)



# A reminder, not a guard: unreadable input or an unusable session id has nothing recorded to check.
try:
    event = json.load(sys.stdin)
except (ValueError, OSError):
    sys.exit(0)
if not isinstance(event, dict) or event.get("stop_hook_active"):
    sys.exit(0)
# A plain folder, even one nested in another repository, has no branch to compare; a broken one is
# reported by session-start, and this reminder must not send the agent after a check that cannot run.
try:
    if not git_active(ROOT):
        sys.exit(0)
except (OSError, subprocess.SubprocessError):
    sys.exit(0)
is_factory = aeion_settings.profile(ROOT)[0] == "factory"
# An on-demand run exists for the factory's receipt. Outside the factory it would take the normal path and mark its
# findings as seen with nobody reading them (an Antigravity Stop after a cancel), so the next real Stop would not ask.
if not is_factory and event.get("on_demand") is True:
    sys.exit(0)
# Human local mode, the default, has no task-closure ritual; team flow and headless factory mode check.
if not is_factory and git("config", "--local", "--get", "aeion.mode").stdout.strip() != "team":
    sys.exit(0)
session = event.get("session_id", "none")
if not isinstance(session, str) or not session or any(char in session for char in "/\\\0"):
    sys.exit(0)
# Each session writes only its own receipt: a reader picks it by session id and checks the session field.
# The id as sent, not the "none" stand-in, so sessions without one never share a receipt.
report = aeion_settings.sign_off_report(event.get("session_id")) if is_factory else None
on_demand = is_factory and event.get("on_demand") is True
findings = []
if is_factory and aeion_settings.unbound_session(session):
    # Every session of this clone without a native id or a nonce shares this key, so no verdict here is its own.
    findings.append(f"{session} is shared by every session of this clone without a native session id or a session "
                    "nonce: no receipt can be this session's. Start a fresh session so its SessionStart mints a "
                    "nonce (knowledge/operations/agent-compatibility.md).")
if report:
    # First, a fresh id in the run marker: the reader accepts only the receipt that names it, so an older receipt
    # that this run cannot replace no longer counts, whatever this run finds.
    run = secrets.token_hex(16)
    marker = aeion_settings.sign_off_run(session)
    temporary_marker = None
    try:
        handle, temporary_marker = tempfile.mkstemp(dir=marker.parent, prefix=f".{marker.name}-", suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(run + "\n")
        os.replace(temporary_marker, marker)
    except OSError as error:
        if temporary_marker:
            Path(temporary_marker).unlink(missing_ok=True)
        print(f"sign-off: could not write the run marker {marker} ({type(error).__name__})", file=sys.stderr)
        findings.append(f"{marker}: the run marker could not be written; this check cannot be recorded.")
    # Before any check: a check or write that fails from here on leaves no older receipt standing in for this one.
    if not remove_factory_report(report):
        print(f"sign-off: could not remove the previous {report}", file=sys.stderr)
        # A receipt that stays is still true only while its inputs are: this run cannot replace it.
        findings.append(f"{report}: the previous receipt could not be removed; this check cannot be recorded.")
    # Every input of the verdict, so a reader can tell when any has moved on since.
    inputs, edited = aeion_settings.sign_off_inputs(ROOT, session)
    checked = {**inputs, "run": run, "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
else:
    edited = aeion_settings.edited_files(session)
    checked = {"base": aeion_settings.resolve_base(ROOT) if is_factory else aeion_settings.sign_off_base(ROOT, edited)}
# Uncertain is no: a log or a base that cannot be read is a finding, never an empty change.
if edited is None:
    findings.append(f"{aeion_settings.edited_log(session)} could not be read: this check cannot see what was edited.")
    edited = set()
# The factory sign-off examines every change since the base, so it needs one even when no hook logged an edit.
if (is_factory or edited) and checked["base"] is None:
    findings.append("git could not name the base this branch is compared against: this check cannot run; "
                    "fetch the base branch or its history.")
base = checked["base"] or ""
# A recovery pointer that describes an older state misleads the next session without a word; say so here.
moved = handovers.behind(ROOT, handovers.folder(ROOT) / f"{session}.md")
if moved:
    findings.append(f"work/handovers/{session}.md is behind ({' and '.join(moved)} moved after it was saved): update "
                    "its Completed and Remaining so a recovery starts from now.")

# On the base (aeion_settings.SIGN_OFF_BASES), only unpushed work counts.
# A listing git cannot give is "cannot say": its finding, and no check that needs the whole list.
changed, complete = set(), True
if base:
    lists = [listed("diff", "--name-only", "-z", f"{base}...HEAD", *SCOPE),
             listed("diff", "--name-only", "-z", "HEAD", *SCOPE),
             listed("diff", "--name-only", "-z", "--cached", "HEAD", *SCOPE),
             listed("ls-files", "--others", "--exclude-standard", "-z", *SCOPE)]
    complete = None not in lists
    if not complete:
        findings.append(LISTING_FAILED)
    changed = set().union(*(names for names in lists if names is not None))
    if is_factory:
        # The checks read the working tree, but a commit takes the index: once something is staged, every path where
        # the index tree differs from the working tree's would be committed unchecked (a later edit, an untracked
        # copy of a path removed from the index, a staged file deleted since, a mode change).
        try:
            partly = unstaged_in_commit()
        except (OSError, subprocess.SubprocessError):
            partly = None
        if partly is None:
            if LISTING_FAILED not in findings:
                findings.append(LISTING_FAILED)
        else:
            findings += [f"{path} is partly staged: the index holds another version than the checked working tree, "
                         "so a commit would take what was not checked. Stage it fully (git add -A) or unstage it "
                         "(git restore --staged)." for path in sorted(partly)]
# Factory: every changed file, however it was written (a shell edit reaches no edit hook). Human: this session's edits.
examined = changed if is_factory else changed & edited
code = sorted(p for p in examined if not p.startswith(DOC_PREFIXES) and not p.endswith(".md"))
screens = [p for p in code if p.endswith(INTERFACE_SUFFIXES)]
# The factory profile checks the doc links of any examined change, docs alone included; the human reminder follows code.
check_links = bool(code) or (is_factory and bool(examined))
if not check_links and not findings:
    if is_factory:
        write_factory_report(report, {"profile": "factory", "session": session, "edited_code": [],
                                      "ui_files_changed": [], "findings": [], "status": "pass", **checked})
    sys.exit(0)

if check_links:
    links = subprocess.run([sys.executable, str(ROOT / "tools/knowledge/doc-links"), "--diff", base, "--worktree"],
                           cwd=ROOT, capture_output=True, text=True, check=False)
    rules = [line for line in links.stdout.splitlines() if line.startswith("RULE L")]
    if is_factory:
        # CI fails on any RULE line anywhere in the tree (an unchanged doc whose source the change deleted, an L4), so
        # the receipt keeps them all and never passes a tree CI rejects.
        findings += rules
    else:
        # The reminder is about this session's edits: L1 names path:line, L2 the doc, L3 the changed file.
        findings += [line for line in rules if any(
            line.startswith((f"RULE L1 {path}:", f"RULE L2 {path}:", f"RULE L3 {path} changed,")) for path in edited)]
    if links.returncode and not rules:
        findings.append("doc-links could not verify this change: run it directly and resolve the check error.")
if code:
    if not is_factory and complete:
        if "work/current.md" not in changed:
            findings.append("work/current.md did not change: update the task's entry, or delete it if the task is done.")
        # The release notes are written as the work lands, not reconstructed at release time.
        if (ROOT / "CHANGELOG.md").exists() and "CHANGELOG.md" not in changed:
            findings.append("CHANGELOG.md did not change: add a line under '## [Unreleased]' for what users will notice.")
    base_names = listed("ls-tree", "--name-only", "-z", base)
    if base_names is None and LISTING_FAILED not in findings:
        findings.append(LISTING_FAILED)
    if base_names is not None and complete:
        new_top = sorted({p.split("/")[0] for p in code if "/" in p} - base_names)
        if new_top and "AGENTS.md" not in changed:
            findings.append(f"new top-level {', '.join(new_top)} but AGENTS.md (repository map) did not change.")
    # A screen is judged on the rendered page, which no hook can see: name the evidence in human mode,
    # and record the changed interface paths in the headless factory receipt.
    if screens and not is_factory:
        findings.append(f"{len(screens)} interface file(s) changed: open each changed screen in a real browser at 375 px "
                        "and 1440 px and walk its navigation (skill sign-off), or report it NOT OBSERVED.")
if is_factory:
    write_factory_report(report, {"profile": "factory", "session": session, "edited_code": code,
                                  "ui_files_changed": screens, "findings": findings,
                                  "status": "needs_fix" if findings else "pass", **checked})
if not findings:
    sys.exit(0)
if on_demand:
    # tools/aeion-settings sign-off --run: the agent reads every finding now; the real Stop still blocks once.
    print("\n".join(findings))
    sys.exit(0)

# Each finding is shown once per session, so a long task is reminded, never looped.
seen_log = Path(tempfile.gettempdir()) / f"claude-sign-off-{session}"
try:
    fd = os.open(seen_log, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        seen = set(f.read().split())
except OSError:
    seen = set()
digest = lambda line: hashlib.sha256(line.encode()).hexdigest()[:16]
fresh = [l for l in findings if digest(l) not in seen]
if not fresh:
    sys.exit(0)
tmp_seen = None
try:
    handle, tmp_seen = tempfile.mkstemp(dir=seen_log.parent, prefix=f".{seen_log.name}-", suffix=".tmp")
    with os.fdopen(handle, "w", encoding="utf-8") as f:
        f.write("".join(item + "\n" for item in sorted(seen | {digest(l) for l in fresh})))
    os.replace(tmp_seen, seen_log)
except OSError:
    if tmp_seen:
        Path(tmp_seen).unlink(missing_ok=True)
if is_factory:
    reason = ("Headless factory sign-off (" + (report or "no receipt: this session's id is unusable") + "): "
              + (str(len(code)) + " code file(s) changed since base." if code else "no code file changed since base.") + "\n"
              + "\n".join(fresh[:10])
              + "\nFix these findings before closing, or justify unchanged docs in the PR/ship-report.")
else:
    reason = ("Sign-off before stopping: " + (str(len(code)) + " code file(s) you edited changed since the base branch."
                                             if code else "no code file you edited changed.") + "\n"
              + "\n".join(fresh[:10])
              + ("\nUpdate them (skill okf-update), or say in your answer why no documented fact changed." if code else ""))
print(json.dumps({"decision": "block", "reason": reason}))
sys.exit(0)
