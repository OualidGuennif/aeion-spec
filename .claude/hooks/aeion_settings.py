# Spec: knowledge/components/framework-mode.md
"""The owner's per-clone settings, read the same way by every hook and tool.

.aeion/settings.json (ignored local state, with or without git) holds:
  doc_gate            "enforce" (the default), "warn" or "off": what the doc gate does before an edit
  framework           the aeion-framework API address; its presence is what turns framework mode on
  framework_snapshot  "current" (the default) or a 64-hex release digest for organization-mode services
  profile             "human" (the default) or "factory": selects the skill set and headless sign-off
AEION_FRAMEWORK_URL, AEION_FRAMEWORK_SNAPSHOT and AEION_PROFILE override the file for one process
tree (CI, a container, a sandbox, Orca); AEION_FRAMEWORK_TOKEN, never stored, is sent to a gateway.
A file that cannot be read fails closed: the gate enforces, framework mode is off, profile is human."""
import hashlib
import http.client
import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from project_files import git_active, project_files

SETTINGS = ".aeion/settings.json"
HEALTH_CACHE = ".aeion/framework-health.json"
# One factory sign-off receipt per session, so one session's result never stands for another's.
SIGN_OFF_REPORTS = ".aeion/sign-off"
# A branch is signed off against where it left develop, or main without one: the first of these that exists.
SIGN_OFF_BASES = ("origin/develop", "develop", "origin/main", "main")
# A session id safe to name a file with; any other id gets no per-session file.
SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
# The key tools/agents/hook.py falls back to for a Devin, Droid or Antigravity session with neither a native id nor
# a session nonce: one per clone, shared by every such session, so it can name no receipt of its own.
UNBOUND_SESSION = re.compile(r"(devin|droid|antigravity)-local-[0-9a-f]{16}")
GATES = ("enforce", "warn", "off")
PROFILES = ("human", "factory")
HUMAN_ONLY_SKILLS = ("adopt", "pr-taste", "retro", "tech-watch", "template-update")
FACTORY_ONLY_SKILLS = ("factory-run", "goldfish-spec")
# The aeion-framework releases this template is written against: from 1.1 up to, not including, 2.0.
# The tech-watch moves both values once a newer release is read and tested.
SUPPORTED = ((1, 1), (2, 0))
TESTED = "1.1.9"
HEALTH_SECONDS = 600
# aeion-framework's code annotation: a comment holding "@req", then the IDs of the requirements the code
# implements on the same line, separated by spaces or commas; "@req:" and "@req(" open it too.
ID = re.compile(r"^[A-Z][A-Z0-9_]*-[0-9]{3,6}\Z")
SNAPSHOT = re.compile(r"^([0-9a-f]{64}|current)\Z")
REQ_MARK = re.compile(r"@req\b[:(]?")
REQ_NEXT = re.compile(r"[ \t]*,?[ \t]*([A-Z][A-Z0-9_]*-[0-9]{3,6})\b")
REQ_GIT = r"@req[:(]?[[:space:]]*[A-Z][A-Z0-9_]*-[0-9]{3,6}"
REQUEST_SECONDS = 3


def req_ids(text):
    """The requirement IDs the @req annotations of a text name, first seen first."""
    ids = []
    for mark in REQ_MARK.finditer(text):
        end = text.find("\n", mark.end())
        end, position = (len(text) if end < 0 else end), mark.end()
        while found := REQ_NEXT.match(text, position, end):
            ids.append(found.group(1))
            position = found.end()
    return list(dict.fromkeys(ids))


def unbound_session(session):
    """Whether session is the per-clone key shared by sessions without a native id or nonce (tools/agents/hook.py)."""
    return isinstance(session, str) and UNBOUND_SESSION.fullmatch(session) is not None


def sign_off_report(session):
    """The factory sign-off receipt of this session, relative to the root, or None for an unusable session id or
    an unbound one, which another session of the clone shares."""
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session) or unbound_session(session):
        return None
    return f"{SIGN_OFF_REPORTS}/{session}.json"


def git_head(root):
    """The commit HEAD names, or None when git cannot say (no repository, no commit yet)."""
    try:
        done = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=root, capture_output=True,
                              text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode:
        return None
    return done.stdout.strip() or None


def work_state(root):
    """A digest of the working tree relative to HEAD, or None when git cannot say: tracked working-tree
    and staged changes (git diff [HEAD / --cached HEAD] --binary, with file mode enforced on POSIX)
    and every untracked, non-ignored entry by lstat kind (symlink target, regular/executable file bytes,
    or nested dir), sorted.
    The ignored .aeion/ state is left out, so writing a receipt never changes the state it records.
    Read-only: git diff refreshes the index it reads, so it reads a copy outside .git."""
    root = Path(root)
    scope = ["--", ".", ":(exclude).aeion"]
    diff_base = ["git", *(["-c", "core.fileMode=true"] if os.name == "posix" else []), "diff"]
    diff_flags = ["--binary", "--no-color", "--no-ext-diff", "--no-textconv"]
    try:
        where = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-path", "index"], cwd=root,
                               capture_output=True, text=True, timeout=30)
        if where.returncode:
            return None
        with tempfile.TemporaryDirectory(prefix="aeion-state-") as scratch:
            index = Path(scratch) / "index"
            try:
                # copy2 keeps the index mtime, which git's racy-entry check compares with each file's.
                shutil.copy2(where.stdout.strip(), index)
            except FileNotFoundError:
                # No index yet: git reads an empty one, as it would in place.
                pass
            env = {**os.environ, "GIT_INDEX_FILE": str(index)}
            diff = subprocess.run([*diff_base, "HEAD", *diff_flags, *scope], cwd=root, env=env,
                                  capture_output=True, timeout=60)
            staged = subprocess.run([*diff_base, "--cached", "HEAD", *diff_flags, *scope], cwd=root, env=env,
                                    capture_output=True, timeout=60)
            others = subprocess.run(["git", "ls-files", "--others", "--exclude-standard", "-z", *scope], cwd=root,
                                    env=env, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if diff.returncode or staged.returncode or others.returncode:
        return None
    digest = hashlib.sha256(b"tracked\0" + diff.stdout + b"\0staged\0" + staged.stdout)
    for name in sorted(set(others.stdout.split(b"\0")) - {b""}):
        path = root / os.fsdecode(name)
        content = hashlib.sha256()
        try:
            st = os.lstat(path)
            # A link is its target, a nested repository (listed as "dir/") its kind, a regular file its
            # executable bit and bytes; symlinks are never followed, and special files fail closed.
            if stat.S_ISLNK(st.st_mode):
                kind = b"symlink"
                content.update(os.fsencode(os.readlink(path)))
            elif name.endswith(b"/") or stat.S_ISDIR(st.st_mode):
                kind = b"dir"
            elif stat.S_ISREG(st.st_mode):
                kind = b"exec" if (st.st_mode & 0o111) else b"file"
                with open(path, "rb") as stream:
                    while chunk := stream.read(1_048_576):
                        content.update(chunk)
            else:
                return None
        except OSError:
            # A file that cannot be read cannot be vouched for.
            return None
        digest.update(b"untracked\0" + kind + b"\0" + name + b"\0" + content.digest())
    return digest.hexdigest()


def edited_log(session):
    """Where the edit hooks (after-edit.py, tools/agents/hook.py) record this session's edited files, one per line."""
    return Path(tempfile.gettempdir()) / f"claude-edited-{session}"


def sign_off_run(session):
    """This session's run marker: the id of its latest factory sign-off run, beside the edited-files log and
    outside .aeion/sign-off/, so a failure that keeps an older receipt in place cannot also keep the marker.
    Its own prefix, so no session's seen log (claude-sign-off-<session>) shares its path."""
    return Path(tempfile.gettempdir()) / f"claude-signoff-run-{session}"


def edited_files(session):
    """The paths this session edited: an empty set without a log, None when the log cannot be read."""
    path = edited_log(session)
    try:
        return set(path.read_text().splitlines()) if path.exists() else set()
    except (OSError, ValueError):
        return None


def sign_off_base(root, edited):
    """The commit the human sign-off compares this session's edits against (resolve_base). "" only when nothing
    was edited. None when the edits cannot be read, or when files were edited and git cannot name the base."""
    if edited is None:
        return None
    if not edited:
        return ""
    return resolve_base(root)


def resolve_base(root):
    """Where HEAD left the first ref of SIGN_OFF_BASES that exists, or None when git cannot name it: no such ref,
    or git merge-base fails or prints nothing (an orphan branch, a shallow clone without the common commit).
    The factory sign-off always needs it. No base is "cannot say", never "nothing changed"."""
    try:
        for ref in SIGN_OFF_BASES:
            found = subprocess.run(["git", "rev-parse", "--verify", "--quiet", ref], cwd=root, capture_output=True,
                                   text=True, timeout=30)
            if found.returncode == 0:
                done = subprocess.run(["git", "merge-base", "HEAD", ref], cwd=root, capture_output=True, text=True,
                                      timeout=30)
                return (done.stdout.strip() or None) if done.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def handover_state(root, session):
    """Digest of this session's handover file, its checkpoint receipt, and whether it is behind,
    so writing or staleness of the git-ignored handover or checkpoint invalidates a factory receipt."""
    try:
        import handovers
    except ImportError:
        return None
    root = Path(root)
    path = handovers.folder(root) / f"{session}.md"
    checkpoint = handovers.receipt_path(root, session)
    payload = {
        "behind": handovers.behind(root, path),
        "handover": handovers.digest(path),
        "checkpoint": handovers.digest(checkpoint),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def sign_off_inputs(root, session):
    """({head, state, edited, base, handover}, this session's edited files or None): everything a factory
    sign-off verdict depends on, recorded by the Stop hook and recomputed by the reader. edited is a digest
    of the sorted edited-files log. base is always resolved, edits or none: the factory sign-off examines every
    file changed since it, by any tool, and that set is a function of base, head and state, so a receipt goes
    stale whenever it moves. A value that cannot be computed is None, which never matches."""
    edited = edited_files(session)
    digest = None if edited is None else hashlib.sha256("\n".join(sorted(edited)).encode()).hexdigest()
    inputs = {
        "head": git_head(root),
        "state": work_state(root),
        "edited": digest,
        "base": resolve_base(root),
        "handover": handover_state(root, session),
    }
    return inputs, edited


def _read_run_marker(session):
    """Read this session's run marker without following symlinks; empty string when missing or unreadable."""
    try:
        fd = os.open(sign_off_run(session), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            return stream.read().strip()
    except (OSError, ValueError):
        return ""


def sign_off_check(root, session):
    """(0, receipt) when this session's factory receipt was written by its latest run and passed for every input
    as it is now, else (1, reason): missing, other session, needs_fix, stale: not the latest check (the run
    marker is missing, unreadable or names another run), stale: HEAD moved, stale: edited files changed,
    stale: base moved, stale: tree changed or stale: handover changed; unbound session for the per-clone key
    of a session without a native id or nonce, whatever file it names. session is a valid id."""
    if unbound_session(session):
        return 1, "unbound session"
    path = Path(root) / sign_off_report(session)
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 1, "missing"
    if not isinstance(receipt, dict):
        return 1, "missing"
    if receipt.get("session") != session:
        return 1, "other session"
    if receipt.get("status") != "pass":
        return 1, "needs_fix"
    # A later run that could not replace this receipt still moved the marker: its verdict, not this one, counts.
    run = _read_run_marker(session)
    if not run or receipt.get("run") != run:
        return 1, "stale: not the latest check"
    # An input that cannot be computed, now or then, never matches.
    current, _ = sign_off_inputs(root, session)
    for key, reason in (("head", "stale: HEAD moved"), ("edited", "stale: edited files changed"),
                        ("base", "stale: base moved"), ("state", "stale: tree changed"),
                        ("handover", "stale: handover changed")):
        if current[key] is None or receipt.get(key) != current[key]:
            return 1, reason
    # Re-check the run marker and receipt presence after computing inputs so a concurrent run cannot slip past.
    if _read_run_marker(session) != run or not path.is_file():
        return 1, "stale: not the latest check"
    return 0, receipt


def load(root):
    """(settings, problem or None); a missing file is an empty, valid one."""
    path = Path(root) / SETTINGS
    if not path.exists():
        return {}, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return {}, f"{SETTINGS} is unreadable ({type(error).__name__}): the doc gate enforces and framework mode is off"
    if not isinstance(data, dict):
        return {}, f"{SETTINGS} is not a JSON object: the doc gate enforces and framework mode is off"
    return data, None


def save(root, data):
    """Write the settings whole: beside the old file, then swapped, so no reader sees half a file."""
    path = Path(root) / SETTINGS
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".settings-", suffix=".json")
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, sort_keys=True)
        stream.write("\n")
    os.chmod(temporary, 0o644)
    os.replace(temporary, path)


def doc_gate(root):
    """(mode, problem or None): enforce unless the owner chose warn or off in a readable file."""
    data, problem = load(root)
    if problem:
        return "enforce", problem
    mode = data.get("doc_gate", "enforce")
    if mode not in GATES:
        return "enforce", f"{SETTINGS} doc_gate {mode!r} is not one of {', '.join(GATES)}: the gate enforces"
    return mode, None


def profile(root):
    """(mode, source "env" | "file" | None, problem or None): human unless set to factory."""
    env = os.environ.get("AEION_PROFILE")
    if env is not None and env.strip():
        value = env.strip()
        if value not in PROFILES:
            return "human", "env", f"AEION_PROFILE {value!r} is not one of {', '.join(PROFILES)}: profile is human"
        return value, "env", None
    data, problem = load(root)
    if problem:
        return "human", "file", problem
    mode = data.get("profile")
    if mode is None:
        return "human", None, None
    if mode not in PROFILES:
        return "human", "file", f"{SETTINGS} profile {mode!r} is not one of {', '.join(PROFILES)}: profile is human"
    return mode, "file", None


def skill_set(root, profile_name=None):
    """Deterministic active and muted native skills for profile_name (human vs factory)."""
    mode = profile_name if profile_name in PROFILES else profile(root)[0]
    skills_dir = Path(root) / ".agents/skills"
    discovered = sorted(
        path.name for path in skills_dir.iterdir() if (path / "SKILL.md").is_file()
    ) if skills_dir.is_dir() else []
    pack = None
    try:
        import aeion_packs
    except ImportError:
        aeion_packs = None  # a clone from before packs keeps the built-in sets
    if aeion_packs is not None:
        # Fail closed on a corrupted pack, whatever the loader raises: fall back to the human profile's muted set.
        try:
            pack, problem = aeion_packs.resolve_profile_pack(root, mode)
        except Exception as exc:  # noqa: BLE001 - any failure of the loader means the human profile
            pack, problem = None, str(exc) or type(exc).__name__
        if problem:
            mode, pack = "human", None
    if pack is not None:
        muted_names = set(pack["skills"]["exclude"])
    else:
        muted_names = set(HUMAN_ONLY_SKILLS if mode == "factory" else FACTORY_ONLY_SKILLS)
    active = [name for name in discovered if name not in muted_names]
    muted = [name for name in discovered if name in muted_names]
    result = {"profile": mode, "active": active, "muted": muted}
    if pack is not None:
        result["pack"] = pack["id"]
        result["pack_sha256"] = pack["pack_sha256"]
    return result


def address_problem(url):
    """Why url cannot be a framework address, or None."""
    if not isinstance(url, str) or not url.strip() or len(url) > 2048:
        return "the address must be a nonempty string"
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return "the address is not a valid http:// or https:// URL"
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "the address must be an http:// or https:// URL with a host"
    if parts.username or parts.password:
        return "the address must not carry credentials; a gateway token goes in AEION_FRAMEWORK_TOKEN"
    if parts.query or parts.fragment:
        return "the address must not carry a query or a fragment"
    try:
        parts.port
    except ValueError:
        return "the address has a port that is not a number from 0 to 65535"
    return None


def framework(root):
    """(address or None, source "env" | "file" | None, problem or None). No address: mode off."""
    env = os.environ.get("AEION_FRAMEWORK_URL")
    if env:
        problem = address_problem(env)
        return (None, "env", f"AEION_FRAMEWORK_URL: {problem}") if problem else (env.strip().rstrip("/"), "env", None)
    data, problem = load(root)
    if problem:
        return None, "file", problem
    url = data.get("framework")
    if url is None:
        return None, None, None
    problem = address_problem(url)
    if problem:
        return None, "file", f"{SETTINGS} framework: {problem}; framework mode is off"
    return url.strip().rstrip("/"), "file", None


def snapshot_problem(value):
    """Why value cannot name an aeion-framework snapshot, or None."""
    if not isinstance(value, str) or not SNAPSHOT.fullmatch(value.strip()):
        return "must be 'current' or a release digest of 64 lowercase hex digits"
    return None


def framework_snapshot(root):
    """(snapshot or None, source "env" | "file" | None, problem or None). Default: 'current'."""
    env = os.environ.get("AEION_FRAMEWORK_SNAPSHOT")
    if env is not None and env.strip():
        problem = snapshot_problem(env)
        if problem:
            return None, "env", f"AEION_FRAMEWORK_SNAPSHOT: {problem}"
        return env.strip(), "env", None
    data, problem = load(root)
    if problem:
        return None, "file", problem
    value = data.get("framework_snapshot")
    if value is None:
        return "current", None, None
    problem = snapshot_problem(value)
    if problem:
        return None, "file", f"{SETTINGS} framework_snapshot: {problem}"
    return value.strip(), "file", None


def supported(version):
    """Whether an aeion-framework version is inside the supported range."""
    try:
        major, minor = (int(part) for part in str(version).split("-")[0].split(".")[:2])
    except ValueError:
        return False
    return SUPPORTED[0] <= (major, minor) < SUPPORTED[1]


class InsecureToken(ValueError):
    """The gateway token would leave this machine in clear text."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib copies the Authorization header to a redirect's target, whatever its host or scheme.
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)
# This machine is reached directly: a proxy from the environment would get the token in clear text and
# could answer as if it were the service.
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def loopback(url):
    """Whether url names this machine."""
    host = urlsplit(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def token_allowed(url):
    """Whether a gateway token may go to url: over https, or to this machine."""
    return urlsplit(url).scheme == "https" or loopback(url)


def request(url, timeout=REQUEST_SECONDS):
    """GET url as JSON: (status, body or None, Retry-After seconds or None). The gateway token, when
    set, travels in a header, only over https or to this machine, which is never reached through a
    proxy; a redirect is answered, not followed. An answer that is not HTTP raises OSError."""
    headers = {"Accept": "application/json, application/problem+json"}
    token = os.environ.get("AEION_FRAMEWORK_TOKEN")
    if token:
        if not token_allowed(url):
            raise InsecureToken("AEION_FRAMEWORK_TOKEN is sent only over https or to this machine; "
                                "give the gateway an https:// address")
        headers["Authorization"] = f"Bearer {token}"
    opener = DIRECT if loopback(url) else OPENER
    try:
        with opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as answer:
            status, raw, retry = answer.status, answer.read(1_048_576), None
    except urllib.error.HTTPError as error:
        status, raw, retry = error.code, b"", error.headers.get("Retry-After")
        try:
            raw = error.read(65_536)
        except (OSError, http.client.HTTPException):
            # The status stands; a body that breaks is no body.
            pass
        finally:
            error.close()
    except http.client.HTTPException as error:
        # Every caller treats OSError as unreachable; this one would end a hook instead.
        raise OSError(f"not an HTTP answer ({type(error).__name__})") from None
    retry = int(retry) if isinstance(retry, str) and retry.strip().isdigit() else None
    try:
        return status, json.loads(raw.decode("utf-8")) if raw else None, retry
    except (UnicodeDecodeError, ValueError):
        return status, None, retry


def health(url, timeout=REQUEST_SECONDS):
    """(version or None, problem or None) from the service's readiness probe; unknown is never ready."""
    try:
        status, body, _ = request(f"{url}/health/ready", timeout)
    except InsecureToken as error:
        return None, str(error)
    except (OSError, ValueError) as error:
        return None, f"{url} is unreachable ({type(error).__name__})"
    if status != 200 or not isinstance(body, dict):
        return None, f"{url}/health/ready answered {status}, not a ready service"
    version = body.get("version")
    if not isinstance(version, str) or not supported(version):
        low, high = SUPPORTED
        return None, (f"{url} runs aeion-framework {version!r}; this template supports "
                      f"{low[0]}.{low[1]} up to {high[0]}.{high[1]} (tested {TESTED})")
    return version, None


def cached_health(root, url, now=None):
    """health(), remembered for ten minutes so a session start never waits on the network twice."""
    now = time.time() if now is None else now
    path = Path(root) / HEALTH_CACHE
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
        if cached.get("url") == url and 0 <= now - cached.get("at", -HEALTH_SECONDS) < HEALTH_SECONDS:
            return cached.get("version"), cached.get("problem")
    except (OSError, ValueError, AttributeError):
        pass
    version, problem = health(url)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"url": url, "at": now, "version": version, "problem": problem}), encoding="utf-8")
    except OSError:
        pass
    return version, problem


def annotated(root, limit=5000):
    """Whether the project's code names aeion-framework requirements (@req ID). Markdown and the passive
    skills pool are prose, never annotations. An unreadable tree answers no: this only drives a hint."""
    root = Path(root)
    try:
        if git_active(root):
            done = subprocess.run(["git", "grep", "-qIE", REQ_GIT, "--", ".", ":!*.md", ":!skills/"],
                                  cwd=root, capture_output=True, timeout=5)
            return done.returncode == 0
        for count, relative in enumerate(project_files(root)):
            if count >= limit:
                return False
            if relative.endswith(".md") or relative.startswith("skills/"):
                continue
            try:
                with open(root / relative, "rb") as stream:
                    if req_ids(stream.read(65_536).decode("utf-8", "ignore")):
                        return True
            except OSError:
                continue
    except (OSError, subprocess.SubprocessError):
        return False
    return False
