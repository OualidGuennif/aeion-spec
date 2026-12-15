# Spec: knowledge/components/aeion-packs.md
"""Declarative Aeion Packs (aeion-pack/v1) and embedded formula validation.

Pure Python stdlib (tomllib), fail-closed, local-only (O_NOFOLLOW component walk, <= 64 KiB).
Maps execution profiles ("human", "factory") to canonical packs under packs/<pack-id>/pack.toml
without breaking legacy clones that have not yet adopted packs/.
"""
from collections import deque
import hashlib
import os
from pathlib import Path
import re
import stat
import tomllib

PACK_SCHEMA = "aeion-pack/v1"
FORMULA_SCHEMA = "aeion-formula/v1"
MAX_FILE_BYTES = 65_536
ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?$")
PROFILE_TO_PACK = {"human": "human-dev", "factory": "autonomous-factory"}
VALID_SIGN_OFF_MODES = ("interactive", "headless")
VALID_TIERS = ("STANDARD", "CRITICAL")
# The control handlers a formula may name: the gates before a merge, the merges, and the steps after one.
# An unknown handler is refused, so a merge cannot hide under another name and skip its gates.
GATE_HANDLERS = frozenset({"wait_j14_undraft", "wait_upstream_dependency", "wait_develop_drain",
                           "check_sensitive_files", "trigger_bot_pr_ci", "wait_ci_green", "check_daily_merge_cap"})
MERGE_HANDLERS = frozenset({"sha_locked_squash_merge", "sha_locked_merge_commit"})
AFTER_MERGE_HANDLERS = frozenset({"publish_github_release", "fast_forward_develop", "wake_downstream_prs",
                                  "verify_deployments"})
CONTROL_HANDLERS = GATE_HANDLERS | MERGE_HANDLERS | AFTER_MERGE_HANDLERS
# A formula key that names a tier must hold a formula of that tier.
FORMULA_KEY_TIERS = {"default_critical": "CRITICAL"}
# The guarded roles, each a table with the fields that keep it from weakening the flow.
ROLE_FIELDS = {"author": {"can_push_main": False, "can_merge": False}, "reviewer": {"read_only": True},
               "secops_sentinel": {"read_only": True, "tools": "none"}}


class PackError(ValueError):
    """Fail-closed error raised whenever a pack or referenced formula is invalid."""


def _validate_rel_parts(rel_path, label):
    if not isinstance(rel_path, str) or not rel_path or rel_path.startswith("/") or "\\" in rel_path:
        raise PackError(f"{label}: invalid relative path {rel_path!r}")
    parts = rel_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise PackError(f"{label}: path traversal or empty segment in {rel_path!r}")
    return parts


def _read_confined_bytes(base_dir, rel_parts, label):
    """Read a regular file strictly inside base_dir without following symlinks at any component."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_dir = getattr(os, "O_DIRECTORY", 0)
    try:
        base_fd = os.open(os.fspath(base_dir), os.O_RDONLY | o_dir | nofollow)
    except OSError as exc:
        raise PackError(f"{label}: cannot open base directory {base_dir}: {exc.strerror}") from None

    current_fd = base_fd
    try:
        for segment in rel_parts[:-1]:
            try:
                next_fd = os.open(segment, os.O_RDONLY | o_dir | nofollow, dir_fd=current_fd)
            except OSError as exc:
                raise PackError(f"{label}: refused directory segment {segment!r}: {exc.strerror}") from None
            os.close(current_fd)
            current_fd = next_fd
        try:
            file_fd = os.open(rel_parts[-1], os.O_RDONLY | nofollow, dir_fd=current_fd)
        except OSError as exc:
            raise PackError(f"{label}: refused file {rel_parts[-1]!r}: {exc.strerror}") from None
    finally:
        os.close(current_fd)

    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            raise PackError(f"{label}: target is not a regular file")
        if st.st_size > MAX_FILE_BYTES:
            raise PackError(f"{label}: exceeds {MAX_FILE_BYTES} bytes ({st.st_size})")
        with os.fdopen(file_fd, "rb") as stream:
            file_fd = -1
            data = stream.read(MAX_FILE_BYTES + 1)
    finally:
        if file_fd >= 0:
            os.close(file_fd)

    if len(data) > MAX_FILE_BYTES:
        raise PackError(f"{label}: exceeds {MAX_FILE_BYTES} bytes")
    return data


def _ancestors(by_id, sid):
    """Every step sid depends on, directly or through other steps."""
    found, queue = set(), deque(by_id[sid].get("needs", []))
    while queue:
        dep = queue.popleft()
        if dep not in found:
            found.add(dep)
            queue.extend(by_id[dep].get("needs", []))
    return found


def _validate_formula_dag(raw_bytes, rel_name):
    try:
        doc = tomllib.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise PackError(f"formula {rel_name}: invalid TOML ({exc})") from None

    if doc.get("schema") != FORMULA_SCHEMA:
        raise PackError(f"formula {rel_name}: schema must be {FORMULA_SCHEMA!r}")
    fid = doc.get("id")
    if not isinstance(fid, str) or not ID_RE.fullmatch(fid):
        raise PackError(f"formula {rel_name}: invalid id {fid!r}")
    version = doc.get("version")
    if not isinstance(version, str) or not SEMVER_RE.fullmatch(version):
        raise PackError(f"formula {rel_name}: invalid version {version!r}")

    policy = doc.get("policy")
    if not isinstance(policy, dict) or policy.get("tier") not in VALID_TIERS:
        raise PackError(f"formula {rel_name}: policy.tier must be one of {VALID_TIERS}")
    tier = policy["tier"]

    steps = doc.get("steps")
    if not isinstance(steps, list) or not steps:
        raise PackError(f"formula {rel_name}: steps must be a non-empty list")

    by_id = {}
    for step in steps:
        if not isinstance(step, dict):
            raise PackError(f"formula {rel_name}: every step must be a table")
        sid = step.get("id")
        if not isinstance(sid, str) or not ID_RE.fullmatch(sid):
            raise PackError(f"formula {rel_name}: invalid step id {sid!r}")
        if sid in by_id:
            raise PackError(f"formula {rel_name}: duplicate step id {sid!r}")
        kind = step.get("kind")
        if kind not in ("control", "work"):
            raise PackError(f"formula {rel_name}: step {sid!r} has invalid kind")
        needs = step.get("needs", [])
        if not isinstance(needs, list) or not all(isinstance(n, str) for n in needs):
            raise PackError(f"formula {rel_name}: step {sid!r} has invalid needs")
        # A control step runs a known handler; a work step names its target and runs no handler.
        if kind == "control" and (not isinstance(step.get("handler"), str) or step["handler"] not in CONTROL_HANDLERS):
            raise PackError(f"formula {rel_name}: control step {sid!r} needs a known handler, "
                            f"not {step.get('handler')!r}")
        if kind == "work" and ("handler" in step or not isinstance(step.get("target"), str) or not step["target"]):
            raise PackError(f"formula {rel_name}: work step {sid!r} needs a target string and no handler")
        for field, kinds in (("read_only", bool), ("tools", str), ("fallback", str)):
            if field in step and not isinstance(step[field], kinds):
                raise PackError(f"formula {rel_name}: step {sid!r} field {field!r} must be a {kinds.__name__}")
        by_id[sid] = step

    indegree = {sid: 0 for sid in by_id}
    edges = {sid: [] for sid in by_id}
    for sid, step in by_id.items():
        for dep in step.get("needs", []):
            if dep not in by_id:
                raise PackError(f"formula {rel_name}: step {sid!r} depends on unknown step {dep!r}")
            edges[dep].append(sid)
            indegree[sid] += 1

    queue = deque(sorted(sid for sid, deg in indegree.items() if deg == 0))
    visited = 0
    while queue:
        cur = queue.popleft()
        visited += 1
        for nxt in edges[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    if visited != len(by_id):
        raise PackError(f"formula {rel_name}: dependency cycle detected")

    # The merge is the one step that changes the base branch: every gate and review must lie on its path.
    merges = sorted(sid for sid, step in by_id.items() if step.get("handler") in MERGE_HANDLERS)
    if len(merges) != 1:
        raise PackError(f"formula {rel_name}: exactly one merge step is required, found {len(merges)}")
    merge_id = merges[0]
    before_ids = _ancestors(by_id, merge_id)
    before_merge = [by_id[sid] for sid in before_ids]
    for handler in ("wait_ci_green", "check_sensitive_files"):
        if not any(step.get("handler") == handler for step in before_merge):
            raise PackError(f"formula {rel_name}: merge step {merge_id!r} must depend on a {handler} gate")
    reviews = [step for step in before_merge if step["kind"] == "work" and step.get("read_only") is True]
    if not any(step["target"] == "codex:gpt-6.2-sol" for step in reviews):
        raise PackError(f"formula {rel_name}: merge step {merge_id!r} must depend on a read-only "
                        "codex:gpt-6.2-sol review")
    if tier == "CRITICAL" and not any(step["target"] == "secops-sentinel" and step.get("tools") == "none"
                                      for step in reviews):
        raise PackError(f"formula {rel_name}: CRITICAL merge step {merge_id!r} must depend on a zero-tool "
                        "secops-sentinel review")
    # Every gate and review in the formula holds the merge back: a quarantine or a merge cap beside the merge,
    # outside its path, would let the merge run while that gate still blocks.
    for sid, step in by_id.items():
        if (step["kind"] == "work" or step["handler"] in GATE_HANDLERS) and sid not in before_ids:
            what = (f"review {sid!r} ({step['target']})" if step["kind"] == "work"
                    else f"gate {sid!r} ({step['handler']})")
            raise PackError(f"formula {rel_name}: merge step {merge_id!r} must depend on {what}")

    # A release, a tag or a branch sync follows the merge; develop fast-forwards only to a merge commit of itself.
    for sid, step in by_id.items():
        if step.get("handler") in AFTER_MERGE_HANDLERS and merge_id not in _ancestors(by_id, sid):
            raise PackError(f"formula {rel_name}: step {sid!r} ({step['handler']}) must depend on the merge step")
        if step.get("handler") == "fast_forward_develop" and by_id[merge_id]["handler"] != "sha_locked_merge_commit":
            raise PackError(f"formula {rel_name}: step {sid!r} fast-forwards develop, which needs the release merged "
                            "with a merge commit (sha_locked_merge_commit): after a squash merge develop's head is "
                            "not in main's history")

    return {"id": fid, "version": version, "tier": tier, "steps": len(steps), "sha256": hashlib.sha256(raw_bytes).hexdigest()}


def _validate_roles(roles, pack_id):
    if roles is None:
        return {}
    if not isinstance(roles, dict):
        raise PackError(f"pack {pack_id}: [roles] must be a table")
    # Every role is a table: reviewer = false would otherwise skip the read_only check.
    for name, role in roles.items():
        if not isinstance(role, dict):
            raise PackError(f"pack {pack_id}: roles.{name} must be a table")
    # The type counts too: read_only = 1 equals True in Python but is no boolean in TOML.
    for name, fields in ROLE_FIELDS.items():
        if name in roles and any(type(roles[name].get(field)) is not type(value) or roles[name][field] != value
                                 for field, value in fields.items()):
            wanted = " and ".join(f"{field} = {str(value).lower() if isinstance(value, bool) else repr(value)}"
                                  for field, value in fields.items())
            raise PackError(f"pack {pack_id}: roles.{name} must enforce {wanted}")
    return roles


def load_pack(root, pack_id):
    """Load, strictly validate, and fingerprint packs/<pack_id>/pack.toml inside root."""
    if not isinstance(pack_id, str) or not ID_RE.fullmatch(pack_id):
        raise PackError(f"invalid pack id {pack_id!r}")
    root_path = Path(root)
    packs_dir = root_path / "packs"
    raw = _read_confined_bytes(packs_dir, [pack_id, "pack.toml"], f"packs/{pack_id}/pack.toml")
    try:
        doc = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise PackError(f"pack {pack_id}: invalid TOML ({exc})") from None

    if doc.get("schema") != PACK_SCHEMA:
        raise PackError(f"pack {pack_id}: schema must be {PACK_SCHEMA!r}")
    if doc.get("id") != pack_id:
        raise PackError(f"pack {pack_id}: id {doc.get('id')!r} does not match directory name")
    version = doc.get("version")
    if not isinstance(version, str) or not SEMVER_RE.fullmatch(version):
        raise PackError(f"pack {pack_id}: invalid version {version!r}")

    alias = doc.get("profile_alias")
    if alias is not None and (not isinstance(alias, str) or alias not in PROFILE_TO_PACK):
        raise PackError(f"pack {pack_id}: unsupported profile_alias {alias!r}")

    skills = doc.get("skills")
    if not isinstance(skills, dict):
        raise PackError(f"pack {pack_id}: [skills] section is required")
    include = skills.get("include", [])
    exclude = skills.get("exclude", [])
    if not isinstance(include, list) or not all(isinstance(s, str) and ID_RE.fullmatch(s) for s in include):
        raise PackError(f"pack {pack_id}: skills.include must be a list of skill names")
    if not isinstance(exclude, list) or not all(isinstance(s, str) and ID_RE.fullmatch(s) for s in exclude):
        raise PackError(f"pack {pack_id}: skills.exclude must be a list of skill names")
    overlap = sorted(set(include) & set(exclude))
    if overlap:
        raise PackError(f"pack {pack_id}: skills listed in both include and exclude: {', '.join(overlap)}")

    sign_off = doc.get("sign_off")
    if not isinstance(sign_off, dict) or sign_off.get("mode") not in VALID_SIGN_OFF_MODES:
        raise PackError(f"pack {pack_id}: sign_off.mode must be one of {VALID_SIGN_OFF_MODES}")
    if not isinstance(sign_off.get("per_session_receipt"), bool):
        raise PackError(f"pack {pack_id}: sign_off.per_session_receipt must be a boolean")

    checks = doc.get("checks", {})
    if not isinstance(checks, dict):
        raise PackError(f"pack {pack_id}: [checks] must be a table")
    req_checks = checks.get("required", [])
    if not isinstance(req_checks, list) or not all(isinstance(c, str) for c in req_checks):
        raise PackError(f"pack {pack_id}: checks.required must be a list of relative paths")
    for chk in req_checks:
        _validate_rel_parts(chk, f"pack {pack_id} check")

    roles = _validate_roles(doc.get("roles"), pack_id)

    formulas_cfg = doc.get("formulas", {})
    if not isinstance(formulas_cfg, dict):
        raise PackError(f"pack {pack_id}: [formulas] must be a table")
    digest = hashlib.sha256()
    digest.update(b"pack.toml\0" + raw)
    compiled_formulas = {}
    pack_dir = packs_dir / pack_id
    for fkey in sorted(formulas_cfg):
        rel = formulas_cfg[fkey]
        parts = _validate_rel_parts(rel, f"pack {pack_id} formula {fkey}")
        fbytes = _read_confined_bytes(pack_dir, parts, f"packs/{pack_id}/{rel}")
        compiled_formulas[fkey] = {"path": rel, **_validate_formula_dag(fbytes, f"packs/{pack_id}/{rel}")}
        wanted_tier = FORMULA_KEY_TIERS.get(fkey)
        if wanted_tier and compiled_formulas[fkey]["tier"] != wanted_tier:
            raise PackError(f"pack {pack_id}: formulas.{fkey} must be a {wanted_tier} formula, "
                            f"not {compiled_formulas[fkey]['tier']}")
        digest.update(b"\0formula\0" + fkey.encode("utf-8") + b"\0" + rel.encode("utf-8") + b"\0" + fbytes)
    # A pack that runs formulas defines the guarded roles that run them: leaving one out would skip its checks.
    if compiled_formulas:
        critical = any(formula["tier"] == "CRITICAL" for formula in compiled_formulas.values())
        missing = sorted({"author", "reviewer", *(["secops_sentinel"] if critical else [])} - set(roles))
        if missing:
            raise PackError(f"pack {pack_id}: a pack with formulas must define roles.{', roles.'.join(missing)}")

    return {
        "schema": PACK_SCHEMA,
        "id": pack_id,
        "version": version,
        "profile_alias": alias,
        "description": str(doc.get("description", "")),
        "skills": {"include": list(include), "exclude": list(exclude)},
        "sign_off": {"mode": sign_off["mode"], "per_session_receipt": sign_off["per_session_receipt"]},
        "formulas": compiled_formulas,
        "roles": roles,
        "checks": {"required": list(req_checks)},
        "pack_sha256": digest.hexdigest(),
        "path": f"packs/{pack_id}/pack.toml",
    }


def discover_packs(root):
    """Return sorted pack directory names under root/packs, refusing symlinks."""
    packs_dir = Path(root) / "packs"
    if not packs_dir.exists() and not packs_dir.is_symlink():
        return []
    if packs_dir.is_symlink() or not packs_dir.is_dir():
        raise PackError("packs/ must be a real directory, not a symlink")
    found = []
    for entry in sorted(packs_dir.iterdir(), key=lambda p: p.name):
        if entry.name.startswith("."):
            continue
        if entry.is_symlink():
            raise PackError(f"packs/{entry.name}: symlinks are forbidden")
        if entry.is_dir():
            found.append(entry.name)
    return found


def resolve_profile_pack(root, profile_name):
    """Resolve human/factory to its pack. Returns (pack_or_None, problem_or_None).

    Legacy repos without a packs/ directory return (None, None) for full backward compatibility.
    Corrupted or symlinked packs fail closed with (None, error_message).
    """
    pack_id = PROFILE_TO_PACK.get(profile_name)
    if not pack_id:
        return None, f"unknown profile {profile_name!r}"
    packs_dir = Path(root) / "packs"
    if not packs_dir.exists() and not packs_dir.is_symlink():
        return None, None
    try:
        return load_pack(root, pack_id), None
    except Exception as exc:  # noqa: BLE001 - whatever breaks the load, the caller falls back to human
        return None, str(exc) or type(exc).__name__


def validate_all_packs(root, check_repo_refs=True):
    """Validate every pack under root/packs and cross-check skills and required checks."""
    root_path = Path(root)
    names = discover_packs(root_path)
    if not names:
        raise PackError("no packs found under packs/")
    loaded = {}
    for name in names:
        loaded[name] = load_pack(root_path, name)
    for prof, canonical in PROFILE_TO_PACK.items():
        if canonical not in loaded:
            raise PackError(f"canonical pack {canonical!r} for profile {prof!r} is missing")

    if check_repo_refs:
        skills_dir = root_path / ".agents/skills"
        if skills_dir.is_dir():
            known_skills = {p.name for p in skills_dir.iterdir() if (p / "SKILL.md").is_file()}
            for name, pack in loaded.items():
                missing_skills = sorted((set(pack["skills"]["include"]) | set(pack["skills"]["exclude"])) - known_skills)
                if missing_skills:
                    raise PackError(f"pack {name}: unknown native skills: {', '.join(missing_skills)}")
        for name, pack in loaded.items():
            for chk in pack["checks"]["required"]:
                if not (root_path / chk).is_file():
                    raise PackError(f"pack {name}: required check missing: {chk}")
    return loaded
