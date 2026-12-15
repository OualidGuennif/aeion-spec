#!/usr/bin/env python3
# Spec: knowledge/policies/security.md
"""Refuse secret paths and unbounded large reads before native tool execution (exit 2)."""
import fnmatch
import json
import os
import posixpath
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from secret_names import (brace_variants, inside_git, is_secret, named_secrets, named_stores, secret_store,
                          secret_under, shell_pattern)

ROOT = Path(__file__).resolve().parents[2]

MAX_INTAKE_BYTES, MAX_INTAKE_LINES = 65536, 400
MAX_SCAN_BYTES = 1024 * 1024
INTAKE_REASON = ("bounded intake: use a Read window of at most 400 lines, head -c 65536, "
                 "or a targeted search with a positive result limit (knowledge/policies/bounded-intake.md)")

def deny(reason):
    print(f"Blocked by .claude/hooks/guard-path.py: {reason} (knowledge/policies/security.md).", file=sys.stderr)
    sys.exit(2)


# The loops that read text from outside (forge, web) and publish what they write.
PUBLISHING = {"middle", "outer", "docs", "security", "watch", "review"}
# What they may still read under .aeion/: their own bodies, and the diff the CI review is given.
LOOP_INPUTS = {(".aeion", "loop-bodies"), (".aeion", "tmp", "pr.diff")}


def main_checkout():
    """The main checkout of this repository: a loop in a worktree still names the project by it."""
    try:
        done = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                              capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ROOT
    return Path(done.stdout.strip()).resolve().parent if done.returncode == 0 and done.stdout.strip() else ROOT


def local_state(target):
    """The project-relative path of a local-state or ignored file, or None; an unverifiable path counts."""
    try:
        rel = target.relative_to(ROOT)
    except ValueError:
        return None
    parts = rel.parts
    if not parts or any(parts[:len(allowed)] == allowed for allowed in LOOP_INPUTS):
        return None
    if parts[0] == ".aeion" or parts[:2] == ("work", "handovers") \
            or re.search(r"\.sqlite\d*(-wal|-shm|-journal)?$", rel.name, re.IGNORECASE):
        return str(rel)
    try:
        done = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--", str(rel)],
                              capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return f"{rel}: whether it is ignored could not be verified"
    if done.returncode == 1:
        return None
    return str(rel) if done.returncode == 0 else f"{rel}: whether it is ignored could not be verified"


def glob_reaches_local_state(pattern):
    """Whether a Glob pattern may list local state: absolute, through .., a wildcard dot folder, or a named one."""
    parts = PurePosixPath(pattern.lower()).parts
    return pattern.startswith(("/", "~", "\\")) or any(
        part == ".." or part.startswith(".aeion") or part == "handovers" or "sqlite" in part
        or (part.startswith(".") and any(c in part for c in "*?[{")) for part in parts)


def check_intake(path, tool, data):
    # An explicit unlimited content search is unbounded wherever it runs, including directories.
    limit = data.get("head_limit", data.get("limit"))
    if tool == "Grep" and type(limit) is int and limit == 0 and data.get("output_mode") not in {"count", "files_with_matches"}:
        deny(INTAKE_REASON)
    if tool not in {"Read", "Grep"} or not path:
        return
    target = Path(path)
    try:
        if not target.exists() or target.is_dir():
            return
        if not target.is_file():
            deny(INTAKE_REASON)
        if tool == "Grep":
            limit = data.get("head_limit", data.get("limit"))
            if data.get("output_mode") in {"count", "files_with_matches"} or (type(limit) is int and 0 < limit <= MAX_INTAKE_LINES):
                return
            limit, offset = None, 1
        else:
            # Read accepts offset 0 as the start of the file, the same window as offset 1.
            limit, offset = data.get("limit"), data.get("offset", 1)
            offset = 1 if type(offset) is int and offset == 0 else offset
        bounded = type(limit) is int and 0 < limit <= MAX_INTAKE_LINES
        if type(offset) is not int or offset < 1:
            deny(INTAKE_REASON)
        if not bounded and target.stat().st_size > MAX_INTAKE_BYTES:
            deny(INTAKE_REASON)
        scanned, total, count = 0, 0, 0
        with target.open("rb") as stream:
            for index in range(offset - 1 + (limit if bounded else MAX_INTAKE_LINES + 1)):
                line = stream.readline(MAX_SCAN_BYTES - scanned + 1)
                if not line:
                    break
                scanned += len(line)
                if scanned > MAX_SCAN_BYTES:
                    deny(INTAKE_REASON)
                if index >= offset - 1:
                    total, count = total + len(line), count + 1
                    if total > MAX_INTAKE_BYTES or count > MAX_INTAKE_LINES:
                        deny(INTAKE_REASON)
    except OSError:
        deny("the intake size could not be verified; " + INTAKE_REASON)


try:
    event = json.load(sys.stdin)
except (ValueError, OSError):
    deny("the hook input could not be read; refusing rather than guessing")
if not isinstance(event, dict) or not isinstance(event.get("tool_input"), dict):
    deny("the hook event must contain a tool_input object")
tool_input = event["tool_input"]
# Grok names the file target_file (read_file) or target_directory (list_dir). The Claude
# settings hook sees that raw payload, so map those names before the path checks.
grok_tools = {
    "read_file": "Read",
    "search_replace": "Edit",
    "write": "Write",
    "grep": "Grep",
    "list_dir": "Glob",
    "run_terminal_command": "Bash",
}
if event.get("tool_name") in grok_tools:
    event["tool_name"] = grok_tools[event["tool_name"]]
if "file_path" not in tool_input and isinstance(tool_input.get("target_file"), str):
    tool_input["file_path"] = tool_input["target_file"]
if ("file_path" not in tool_input and "path" not in tool_input
        and isinstance(tool_input.get("target_directory"), str)):
    tool_input["file_path"] = tool_input["target_directory"]
path = tool_input.get("file_path", tool_input.get("filePath", tool_input.get("path", tool_input.get("notebook_path"))))
if path is None and event.get("tool_name") in {"Grep", "Glob"}:
    path = ""
elif not isinstance(path, str) or (not path and event.get("tool_name") not in {"Grep", "Glob"}):
    deny("the tool path must be a nonempty string")
if "\0" in path:
    deny("the tool path contains a null byte")
# A symlink with an ordinary name may point at a secret or the git config file, so its target counts too.
try:
    cwd = event.get("cwd") if isinstance(event.get("cwd"), str) else "."
    paths = [path, str((Path(cwd) / path).resolve())] if path else [path]
except (OSError, RuntimeError):
    deny("the path could not be resolved; name the file itself")
for candidate in paths:
    name = PurePosixPath(candidate).name
    # A credential store with an ordinary name (.kube/config) is told by the folders above it.
    held = name if is_secret(name) else secret_store(candidate)
    if held:
        print(f"Blocked by .claude/hooks/guard-path.py: {held} holds secrets and is never opened "
              f"(knowledge/policies/security.md).", file=sys.stderr)
        sys.exit(2)
    # Writing the git config file sets aeion.mode or core.hooksPath without guard-bash's git config checks.
    # The path is normalized and case folded: .git//config and .GIT/Config are the same file on APFS.
    if event.get("tool_name") not in {"Read", "Grep", "Glob"} and re.search(
            r"(^|/)\.git/(config|config\.worktree|worktrees/[^/]+/config\.worktree)$", posixpath.normpath(candidate).lower()):
        deny("the git config file is changed with git config, never edited directly")
    # The doc gate and the framework address are the owner's, like aeion.mode: an agent never sets them.
    if event.get("tool_name") not in {"Read", "Grep", "Glob"} and re.search(
            r"(^|/)\.aeion/settings\.json$", posixpath.normpath(candidate).lower()):
        deny("the doc gate and the framework address are the owner's settings; the owner runs tools/aeion-settings")
target = Path(paths[-1]) if path else Path(cwd).resolve()
# A loop reads and writes its own project only; the retro also reads this project's session transcripts.
loop = os.environ.get("AEION_LOOP")
reads = event.get("tool_name") in {"Read", "Grep", "Glob"}
if loop:
    allowed = [ROOT]
    if loop == "retro" and reads:
        projects = Path.home().resolve() / ".claude/projects"
        for checkout in dict.fromkeys((main_checkout(), ROOT)):
            allowed.append(projects / re.sub(r"[^A-Za-z0-9-]", "-", str(checkout)))
    if not any(target == a or a in target.parents for a in allowed):
        deny(f"the {loop} loop works inside {ROOT} only")
    # The retro turns comments into proposals a human reviews; a skill or rule it wrote would run in later sessions.
    proposals = ROOT / ".aeion/retro-proposals"
    if loop == "retro" and not reads and not (target == proposals or proposals in target.parents):
        deny("the retro loop writes only under .aeion/retro-proposals/; the owner moves the proposals it keeps")
    # A job that reads outside text and publishes could post what it reads: no local state, no ignored file.
    if loop in PUBLISHING and reads:
        found = local_state(target)
        if found:
            deny(f"the {loop} loop reads outside text and publishes, so it reads no ignored or local-state file ({found})")
        # A Glob pattern names what it lists: none under local state, none through .. or from /.
        pattern = tool_input.get("pattern") if event.get("tool_name") == "Glob" else ""
        if not isinstance(pattern, str) or glob_reaches_local_state(pattern):
            deny(f"the {loop} loop reads outside text and publishes, so it lists no ignored or local-state file "
                 f"(Glob {pattern!r}); name a tracked folder")
# Grep's glob filter picks the files it reads, so a glob that names a secret is a read of it.
names = None
if event.get("tool_name") == "Grep" and tool_input.get("glob") is not None:
    if not isinstance(tool_input["glob"], str):
        deny("the Grep glob must be a string")
    try:
        variants = brace_variants(tool_input["glob"])
    except ValueError:
        deny("the Grep glob could not be verified; name the files explicitly")
    names = [PurePosixPath(p).name for p in variants]
    # A negated glob (!.env) leaves a file out, so it names nothing that is read.
    if any(is_secret(n) or named_secrets(n) for n in names if not n.startswith("!")) or any(
            named_stores(v) for v in variants if not v.startswith("!")):
        deny("the Grep glob names a secret file, which is never opened")
# Outside a git work tree Grep honours no .gitignore and reads every file under its folder.
if event.get("tool_name") == "Grep" and target.is_dir() and not inside_git(target):
    globs = None if not names or any(n.startswith("!") for n in names) else [shell_pattern(n).lower() for n in names]
    found = secret_under(target, keep=globs and (lambda n: any(fnmatch.fnmatchcase(n.lower(), g) for g in globs)))
    if found is None:
        deny(f"Grep would search {target}, too many files to check for secret files; search a smaller folder")
    if found:
        deny(f"Grep would read the secret file {found} under {target}")
check_intake(path, event.get("tool_name", "Read"), tool_input)
sys.exit(0)
