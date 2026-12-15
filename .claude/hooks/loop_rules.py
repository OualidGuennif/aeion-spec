# Spec: knowledge/policies/security.md
"""The Bash rules of an unattended loop, for guard-bash.py.

A loop reads text it did not write (issues, pull requests, web pages), so these rules bound what an
instruction hidden there could make git or gh do. Each check takes the simple commands guard-bash
parsed (wrappers and assignments removed) and returns the reason it refuses, or None."""
import re
import shlex
from pathlib import Path, PurePosixPath

LOOP_BODIES = ".aeion/loop-bodies/"
# The labels a loop may set; readiness (agent-ready) and severity:high are a maintainer's call.
TRIAGE_LABELS = {"loop:outer", "needs-owner", "severity:low", "severity:medium"}
# CI runs read through fields a stranger cannot write: no title, no branch name.
RUN_FIELDS = {"databaseId", "workflowName", "status", "conclusion", "event", "createdAt"}
# The jobs whose input is pull-request review comments; no loop reads issue comments.
COMMENT_READERS = {"middle", "retro"}
PUBLISH = {("issue", "create"), ("issue", "comment"), ("issue", "edit"), ("pr", "create"), ("pr", "comment"),
           ("pr", "edit"), ("pr", "review")}
GIT_GLOBAL_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}
REMOTE_COMMANDS = {"push", "fetch", "pull", "ls-remote"}


def abbreviates(arg, option, shortest):
    """Whether arg names option the way git accepts it: the full name or a unique prefix of it."""
    name = arg.split("=", 1)[0]
    return len(name) >= len(shortest) and option.startswith(name)


def git_refusal(words):
    """A git option that writes a file or runs a program, or a remote other than origin."""
    rest = list(words[1:])
    while rest and rest[0].startswith("-"):
        flag = rest.pop(0)
        if flag in GIT_GLOBAL_VALUE and rest:
            rest.pop(0)
    if not rest:
        return None
    sub, args = rest[0], rest[1:]
    if sub in {"clone", "submodule"} or sub == "remote" and {"add", "set-url", "rename"} & set(args):
        return f"a loop never adds or follows another remote (git {sub})."
    for arg in args:
        if arg == "--":
            break
        if abbreviates(arg, "--output", "--ou") or abbreviates(arg, "--output-directory", "--ou"):
            return "a loop's git writes no file through --output."
        if abbreviates(arg, "--ext-diff", "--ext") or abbreviates(arg, "--exec", "--exe") \
                or abbreviates(arg, "--upload-pack", "--up") or abbreviates(arg, "--receive-pack", "--rece"):
            return "a loop's git runs no other program (--ext-diff, --exec, --upload-pack, --receive-pack)."
        if abbreviates(arg, "--no-index", "--no-i"):
            return "a loop's git compares no file outside the repository (--no-index)."
        if sub in REMOTE_COMMANDS and abbreviates(arg, "--repo", "--rep"):
            return "a loop pushes and fetches through origin only."
        if sub == "format-patch" and re.fullmatch(r"-[a-zA-Z0-9]*o.*", arg):
            return "a loop's git writes no file through -o."
        if sub == "rebase" and re.fullmatch(r"-[a-zA-Z]*x.*", arg):
            return "a loop's git runs no other program (rebase -x)."
        if sub == "add" and (abbreviates(arg, "--force", "--f") or re.fullmatch(r"-[a-zA-Z]*f[a-zA-Z]*", arg)):
            return "a loop never adds an ignored file (git add -f)."
    positional = [a for a in args if not a.startswith("-")]
    if sub in REMOTE_COMMANDS and positional and positional[0] != "origin":
        return "a loop pushes and fetches through origin only, never a URL or a path."
    return None


def option_values(args, long_names, short):
    """The values given to a gh option: --name v, --name=v, -s v, -sv, and after any clustered flags (-dl v)."""
    values = []
    for i, arg in enumerate(args):
        name, _, value = arg.partition("=")
        if any(abbreviates(name, long_name, long_name[:3]) for long_name in long_names) and name.startswith("--"):
            values.append(value if "=" in arg else (args[i + 1] if i + 1 < len(args) else ""))
        # A cluster may hold any boolean flag (-d, -f, -w, -e) before the one that takes the value.
        elif short and re.fullmatch(rf"-[a-zA-Z]*?{short}(.*)", arg):
            attached = re.fullmatch(rf"-[a-zA-Z]*?{short}(.*)", arg).group(1)
            values.append(attached or (args[i + 1] if i + 1 < len(args) else ""))
    return values


def body_file_refusal(args, workdir):
    for i, arg in enumerate(args):
        if re.fullmatch(r"-[^-]*F.*", arg) and arg != "-F":
            return f"a loop passes a body file as a separate word: -F {LOOP_BODIES}<name>.md."
        if arg in ("-F", "--body-file") or arg.startswith("--body-file="):
            body = arg.split("=", 1)[1] if "=" in arg else (args[i + 1] if i + 1 < len(args) else "")
            if not re.fullmatch(re.escape(LOOP_BODIES) + r"[\w.-]+", body) or ".." in body \
                    or (workdir / body).is_symlink() or (workdir / LOOP_BODIES).is_symlink():
                return f"a loop publishes only body files under {LOOP_BODIES}."
    return None


def gh_refusal(words, loop, workdir):
    args = words[1:]
    pair = tuple(args[:2])
    if args[:1] == ["api"]:
        return "a loop never calls the raw GitHub API."
    if any(abbreviates(a, "--repo", "--rep") or re.fullmatch(r"-[a-zA-Z]*R.*", a) for a in args):
        return "a loop works on this repository only (--repo)."
    if pair in PUBLISH:
        if any(a == "--recover" or a.startswith("--recover=") for a in args):
            return "a loop does not recover input from local files."
        refusal = body_file_refusal(args[2:], workdir)
        if refusal:
            return refusal
        labels = option_values(args[2:], ("--label", "--add-label"), "l")
        names = {name.strip() for value in labels for name in value.split(",")}
        if names - TRIAGE_LABELS:
            return ("a loop sets only the triage labels (" + ", ".join(sorted(TRIAGE_LABELS)) + "); "
                    "agent-ready and severity:high are a maintainer's call.")
    if pair in {("issue", "comment"), ("pr", "comment")}:
        # An inline body, the editor, the browser or an edit of an older comment all bypass the body file.
        inline = [a for a in args[2:] if a in ("--body", "--edit-last", "--editor", "--web")
                  or a.startswith("--body=") or re.fullmatch(r"-[a-zA-Z]*[bew].*", a)]
        if inline or not any(a in ("-F", "--body-file") or a.startswith("--body-file=") for a in args[2:]):
            return f"a loop comments from a body file only: -F {LOOP_BODIES}<name>.md."
    # A list reads the same threads as a view (--json comments), so both are judged.
    if pair in {("issue", "view"), ("issue", "list"), ("pr", "view"), ("pr", "list")} \
            and (loop not in COMMENT_READERS or pair[0] == "issue"):
        fields = {f for value in option_values(args[2:], ("--json",), "") for f in value.split(",")}
        if any(abbreviates(a, "--comments", "--com") for a in args[2:]) \
                or any(re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", a) for a in args[2:]) \
                or fields & {"comments", "reviews", "latestReviews"}:
            return "a loop reads no comment thread: anyone can write one."
    if pair == ("run", "list"):
        fields = [f for value in option_values(args[2:], ("--json",), "") for f in value.split(",")]
        if not fields or set(fields) - RUN_FIELDS:
            return "a loop lists CI runs as --json " + ",".join(sorted(RUN_FIELDS)) + ": no title or branch name."
    return None


def loop_refusal(commands, loop, workdir):
    """The reason a loop may not run one of these simple commands, or None."""
    for words in commands:
        name = PurePosixPath(words[0]).name if words else ""
        reason = git_refusal(words) if name == "git" else gh_refusal(words, loop, workdir) if name == "gh" else None
        if reason:
            return reason
    return None


def read_only_refusal(command, workdir, production):
    """A read-only loop runs fixed checks, gh reads and finding/review comments, one command at a time."""
    fixed = {"git log -5 --oneline", "git diff --stat", "git diff --check", "git status --short",
             "tools/knowledge/knowledge-check", "tools/knowledge/doc-links", "tools/repo-health/repo-health"}
    try:
        words = shlex.split(command)
    except ValueError:
        return "the read-only loop command could not be parsed."
    forge = (len(words) >= 3 and words[0] == "gh" and ((words[1] == "issue" and words[2] in {"list", "view", "create", "comment"})
             or (words[1] == "pr" and words[2] in {"list", "view", "checks", "diff", "comment"})
             or words[1:3] == ["run", "list"]))
    doc_for = (len(words) == 3 and words[:2] == ["tools/knowledge/doc-links", "--for"]
               and re.fullmatch(r"[\w.-]+(/[\w.-]+)*", words[2]) and ".." not in words[2].split("/"))
    if command.strip() not in fixed and not (forge or doc_for or production and command.strip() == production):
        return "this loop permits fixed read-only checks and finding/review comments only."
    if any(char in command for char in ";|&<>`$\n"):
        return f"read-only loops do not accept shell composition; write finding text to {LOOP_BODIES}<name>.md."
    if not forge:
        return None
    # --jq/-q run gojq (env prints the environment), --template/-t a Go template, --repo/-R another
    # repository; on create, -t is the title.
    short = "qR" + ("t" if words[2] in {"list", "view", "checks"} else "")
    for word in words[3:]:
        if word.split("=", 1)[0] in ("--jq", "--template", "--repo") or re.fullmatch(rf"-[^-]*[{short}].*", word):
            return "read-only loops print issues and pull requests as gh formats them, for this repository only."
    if any(w == "--recover" or w.startswith("--recover=") for w in words):
        return "read-only loops do not recover input from local files."
    return body_file_refusal(words[3:], Path(workdir))
