#!/usr/bin/env python3
# Spec: knowledge/components/openshell.md
"""Zero-trust archive & GitHub repository quarantine, symlink guard, and secret scrubber."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import resource
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import traceback
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

MAX_ARCHIVE_BYTES = 100 * 1024 * 1024  # 100 MiB compressed upload ceiling
MAX_EXPANDED_BYTES = 250 * 1024 * 1024  # 250 MiB uncompressed ceiling
MAX_FILES = 15_000
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_EXPANSION_RATIO = 25.0
MAX_REJECTED_ENTRIES = 100
MAX_REJECTED_ENTRY_CHARS = 300

# The end-of-central-directory records of a zip, read for the entry count before zipfile loads the directory.
_ZIP_EOCD_SIG = b"PK\x05\x06"
_ZIP_EOCD_SIZE = 22
_ZIP64_EOCD_SIG = b"PK\x06\x06"
_ZIP64_EOCD_SIZE = 56
_ZIP64_LOCATOR_SIG = b"PK\x06\x07"
_ZIP64_LOCATOR_SIZE = 20

# How json.dumps(ensure_ascii=False) grows a string: one extra byte per short escape, five per \u00XX.
_JSON_SHORT_ESCAPES = '"\\\b\f\n\r\t'
_JSON_UNICODE_ESCAPES = [chr(c) for c in range(0x20) if chr(c) not in "\b\f\n\r\t"]

GITHUB_REPO_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})(?:\.git)?/?$"
)

SKIPPED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".next",
    "dist",
    "build",
    "target",
}

SECRET_PATTERNS = [
    (re.compile(r"sk-ant-[A-Za-z0-9_-]{16,}"), "[REDACTED_ANTHROPIC_KEY]"),
    (re.compile(r"sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9_]{20,}"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "[REDACTED_GITHUB_PAT]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED_AWS_KEY]"),
    (
        re.compile(
            r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PRIVATE )?PRIVATE KEY-----[\s\S]*?-----END [^-]+-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
]


def _validate_rel_path(raw_name: str) -> PurePosixPath | None:
    cleaned = raw_name.replace("\\", "/")
    if "\x00" in cleaned or cleaned.startswith("/") or ":" in cleaned:
        return None
    parts = [p for p in PurePosixPath(cleaned).parts if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    if any(part in SKIPPED_DIRS for part in parts):
        return None
    # Strip top-level archive folder if GitHub-style tarball/zip prefix isn't handled yet
    return PurePosixPath(*parts)


def _reject(rejected: list[str], name: object, reason: str) -> None:
    """Records one rejected entry while fewer than the cap are held, each cut to its character limit."""
    # Bounded as entries arrive, so an archive of many bad names never grows the list.
    if len(rejected) >= MAX_REJECTED_ENTRIES:
        return
    rejected.append(f"{str(name)[:MAX_REJECTED_ENTRY_CHARS]}: {reason}"[:MAX_REJECTED_ENTRY_CHARS])


def _scrub_bytes(rel_path: str, raw: bytes) -> tuple[bytes, int, bool]:
    basename = PurePosixPath(rel_path).name.lower()
    if basename.startswith(".env") or basename.endswith((".pem", ".key", ".p12", ".pfx")):
        return b"# [QUARANTINED SENSITIVE FILE CONTENT REDACTED]\n", 1, True
    if b"\x00" in raw[:4096]:
        # Binary blob: skip storing inside text index unless small metadata
        return b"", 0, False
    text = raw.decode("utf-8", errors="replace")
    redactions = 0
    for pattern, replacement in SECRET_PATTERNS:
        text, count = pattern.subn(replacement, text)
        redactions += count
    return text.encode("utf-8"), redactions, False


def _json_string_bytes(text: str, utf8_bytes: int) -> int:
    """The UTF-8 bytes json.dumps(text, ensure_ascii=False) writes, counted without building that copy."""
    short = sum(text.count(ch) for ch in _JSON_SHORT_ESCAPES)
    unicode_escapes = sum(text.count(ch) for ch in _JSON_UNICODE_ESCAPES)
    return utf8_bytes + 2 + short + 5 * unicode_escapes


def _entry_output_bytes(key: str, value: str, value_utf8_bytes: int) -> int:
    """The bytes one "key": "value" entry adds to the JSON result, with its ", " separator."""
    # surrogatepass: a path with an undecodable byte is counted too, at no less than what is written.
    key_bytes = len(key.encode("utf-8", errors="surrogatepass"))
    return _json_string_bytes(key, key_bytes) + _json_string_bytes(value, value_utf8_bytes) + 4


def _add_file_to_snapshot(
    files: dict[str, str],
    rejected: list[str],
    rel_path: str,
    raw: bytes,
    output_bytes: int = 0,
    max_output_bytes: int | None = None,
) -> tuple[int, int]:
    """Adds one scrubbed file; returns the result's output bytes so far and the file's redactions."""
    if len(raw) > MAX_FILE_BYTES:
        _reject(rejected, rel_path, "exceeds 2 MiB per-file text limit")
        return output_bytes, 0
    scrubbed, redactions, _is_env = _scrub_bytes(rel_path, raw)
    if not scrubbed:
        return output_bytes, redactions
    text = scrubbed.decode("utf-8", errors="replace")
    if max_output_bytes is not None:
        # Stop before the result outgrows the caller's limit, not after it was built and written.
        output_bytes += _entry_output_bytes(rel_path, text, len(scrubbed))
        if output_bytes > max_output_bytes:
            limit_mib = max_output_bytes / (1024 * 1024)
            raise ValueError(
                f"Import exceeds the {limit_mib:g} MiB text limit for this session; "
                "sign in to import larger sources."
            )
    files[rel_path] = text
    return output_bytes, redactions


def _zip_declared_entries(archive_path: Path) -> int:
    """The entry count a zip's end-of-central-directory records declare (the larger of the classic and
    ZIP64 counts), or 0 when there is no such record and zipfile is left to refuse the file."""
    with archive_path.open("rb") as fh:
        size = fh.seek(0, os.SEEK_END)
        # The record ends the file, after a comment of at most 65,535 bytes.
        tail_start = max(0, size - _ZIP_EOCD_SIZE - 0xFFFF)
        fh.seek(tail_start)
        tail = fh.read()
        at = tail.rfind(_ZIP_EOCD_SIG)
        if at < 0 or len(tail) - at < _ZIP_EOCD_SIZE:
            return 0
        (count,) = struct.unpack("<H", tail[at + 10 : at + 12])
        # A ZIP64 record and its locator sit right before the classic record.
        eocd_pos = tail_start + at
        zip64_pos = eocd_pos - _ZIP64_LOCATOR_SIZE - _ZIP64_EOCD_SIZE
        if zip64_pos >= 0:
            fh.seek(zip64_pos)
            block = fh.read(_ZIP64_EOCD_SIZE + _ZIP64_LOCATOR_SIZE)
            if block[:4] == _ZIP64_EOCD_SIG and block[_ZIP64_EOCD_SIZE : _ZIP64_EOCD_SIZE + 4] == _ZIP64_LOCATOR_SIG:
                (count64,) = struct.unpack("<Q", block[32:40])
                count = max(count, count64)
        return count


def _quarantine_zip(archive_path: Path, max_output_bytes: int | None = None) -> dict[str, Any]:
    compressed_bytes = archive_path.stat().st_size
    if compressed_bytes > MAX_ARCHIVE_BYTES:
        raise ValueError(f"Archive exceeds 100 MiB ceiling ({compressed_bytes} bytes).")

    files: dict[str, str] = {}
    rejected: list[str] = []
    expanded_total = 0
    redactions_total = 0
    output_bytes = 0

    # Refused before zipfile reads the central directory into memory.
    if _zip_declared_entries(archive_path) > MAX_FILES:
        raise ValueError(f"Archive exceeds file count limit ({MAX_FILES}).")

    with zipfile.ZipFile(archive_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_FILES:
            raise ValueError(f"Archive exceeds file count limit ({MAX_FILES}).")
        for info in infos:
            mode = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                _reject(rejected, info.filename, "symlink rejected")
                continue
            if info.is_dir():
                continue
            rel = _validate_rel_path(info.filename)
            if rel is None:
                if not any(part in SKIPPED_DIRS for part in info.filename.split("/")):
                    _reject(rejected, info.filename, "unsafe or traversal path")
                continue
            expanded_total += info.file_size
            if expanded_total > MAX_EXPANDED_BYTES:
                raise ValueError("Zip bomb protection triggered: expanded size exceeds 250 MiB.")
            if compressed_bytes > 0 and (expanded_total / compressed_bytes) > MAX_EXPANSION_RATIO and expanded_total > 10 * 1024 * 1024:
                raise ValueError("Zip bomb protection triggered: abnormal compression ratio.")
            if len(files) >= MAX_FILES:
                _reject(rejected, rel, "skipped past file count limit")
                continue
            with zf.open(info, "r") as fh:
                raw = fh.read(MAX_FILE_BYTES + 1)
            if len(raw) > MAX_FILE_BYTES:
                _reject(rejected, rel, "file larger than 2 MiB")
                continue
            output_bytes, red = _add_file_to_snapshot(
                files, rejected, rel.as_posix(), raw, output_bytes, max_output_bytes
            )
            redactions_total += red

    return _finalize_snapshot(files, rejected, expanded_total, redactions_total)


def _quarantine_tar(archive_path: Path, max_output_bytes: int | None = None) -> dict[str, Any]:
    compressed_bytes = archive_path.stat().st_size
    if compressed_bytes > MAX_ARCHIVE_BYTES:
        raise ValueError(f"Archive exceeds 100 MiB ceiling ({compressed_bytes} bytes).")

    files: dict[str, str] = {}
    rejected: list[str] = []
    expanded_total = 0
    redactions_total = 0
    output_bytes = 0

    with tarfile.open(archive_path, "r:*") as tf:
        while True:
            member = tf.next()
            if member is None:
                break
            # tarfile keeps every member it has read; dropped here, the walk holds one at a time.
            tf.members.clear()
            if len(files) >= MAX_FILES:
                _reject(rejected, member.name, "file count limit reached")
                break
            if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
                _reject(rejected, member.name, "special/link entry rejected")
                continue
            if not member.isfile():
                continue
            rel = _validate_rel_path(member.name)
            if rel is None:
                if not any(part in SKIPPED_DIRS for part in member.name.split("/")):
                    _reject(rejected, member.name, "unsafe or traversal path")
                continue
            expanded_total += member.size
            if expanded_total > MAX_EXPANDED_BYTES:
                raise ValueError("Archive bomb protection triggered: expanded size exceeds 250 MiB.")
            if compressed_bytes > 0 and (expanded_total / compressed_bytes) > MAX_EXPANSION_RATIO and expanded_total > 10 * 1024 * 1024:
                raise ValueError("Archive bomb protection triggered: abnormal compression ratio.")
            extracted = tf.extractfile(member)
            if extracted is None:
                continue
            raw = extracted.read(MAX_FILE_BYTES + 1)
            if len(raw) > MAX_FILE_BYTES:
                _reject(rejected, rel, "file larger than 2 MiB")
                continue
            output_bytes, red = _add_file_to_snapshot(
                files, rejected, rel.as_posix(), raw, output_bytes, max_output_bytes
            )
            redactions_total += red

    return _finalize_snapshot(files, rejected, expanded_total, redactions_total)


def _quarantine_directory(root_dir: Path, max_output_bytes: int | None = None) -> dict[str, Any]:
    files: dict[str, str] = {}
    rejected: list[str] = []
    expanded_total = 0
    redactions_total = 0
    output_bytes = 0

    resolved_root = root_dir.resolve()
    for current, dirs, filenames in os.walk(resolved_root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED_DIRS)
        cur_path = Path(current)
        for fname in sorted(filenames):
            fpath = cur_path / fname
            rel_posix = PurePosixPath(*fpath.relative_to(resolved_root).parts).as_posix()
            # The cap ends the whole walk: breaking one folder's loop let every later folder add more.
            if len(files) >= MAX_FILES:
                _reject(rejected, rel_posix, "file count limit reached, the rest of the tree skipped")
                return _finalize_snapshot(files, rejected, expanded_total, redactions_total)
            if fpath.is_symlink():
                _reject(rejected, rel_posix, "symlink rejected")
                continue
            try:
                fd = os.open(fpath, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            except OSError as exc:
                _reject(rejected, rel_posix, f"open blocked ({exc})")
                continue
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    _reject(rejected, rel_posix, "non-regular file rejected")
                    continue
                if expanded_total + st.st_size > MAX_EXPANDED_BYTES:
                    raise ValueError("Repository exceeds 250 MiB quarantined ceiling.")
                raw = os.read(fd, MAX_FILE_BYTES + 1)
            finally:
                os.close(fd)
            expanded_total += len(raw)
            if len(raw) > MAX_FILE_BYTES:
                _reject(rejected, rel_posix, "file larger than 2 MiB")
                continue
            output_bytes, red = _add_file_to_snapshot(
                files, rejected, rel_posix, raw, output_bytes, max_output_bytes
            )
            redactions_total += red

    return _finalize_snapshot(files, rejected, expanded_total, redactions_total)


def _finalize_snapshot(
    files: dict[str, str],
    rejected: list[str],
    expanded_total: int,
    redactions_total: int,
) -> dict[str, Any]:
    hasher = hashlib.sha256()
    for rel in sorted(files):
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(files[rel].encode("utf-8"))
        hasher.update(b"\0")
    return {
        "totalBytes": expanded_total,
        "fileCount": len(files),
        "quarantinedCount": len(files),
        "redactedSecretsCount": redactions_total,
        # Bounded as they were recorded (_reject): at most 100 entries of 300 characters.
        "rejectedEntries": rejected,
        "rootDigest": hasher.hexdigest(),
        "files": files,
    }


def _quarantine_github(
    url: str, token: str | None, max_output_bytes: int | None = None
) -> dict[str, Any]:
    match = GITHUB_REPO_RE.match(url.strip())
    if not match:
        raise ValueError(
            "Invalid GitHub repository URL. Must match https://github.com/<owner>/<repo>."
        )
    owner, repo = match.group(1), match.group(2)
    canonical_url = f"https://github.com/{owner}/{repo}.git"

    with tempfile.TemporaryDirectory(prefix="aeion-gh-") as tmp:
        dest = Path(tmp) / "checkout"
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_LFS_SKIP_SMUDGE": "1",
        }
        if token:
            basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
            env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {basic}"

        proc = subprocess.run(
            [
                "git",
                "clone",
                "--depth=1",
                "--no-recurse-submodules",
                "--single-branch",
                canonical_url,
                str(dest),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        if proc.returncode != 0:
            err = proc.stderr.strip().replace(token or "__NO_TOKEN__", "[REDACTED]")
            raise ValueError(f"GitHub read-only clone failed: {err[:300]}")

        git_dir = dest / ".git"
        if git_dir.exists():
            shutil.rmtree(git_dir)
        return _quarantine_directory(dest, max_output_bytes)


def _read_max_output_bytes(raw: Any) -> int | None:
    """No limit when absent; anything but a positive integer is refused, never read as no limit."""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise ValueError("maxOutputBytes must be a positive integer.")
    return raw


def _apply_memory_limit(raw: Any) -> None:
    """Caps this process's data segment, and so its children's (git clone); absent means no cap.
    Anything but a positive integer is refused, and a cap that cannot be set fails the run."""
    if raw is None:
        return
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise ValueError("maxMemoryBytes must be a positive integer.")
    resource.setrlimit(resource.RLIMIT_DATA, (raw, raw))


def main() -> int:
    payload = json.loads(sys.stdin.read())
    # Before any archive or clone work, so every allocation of the run counts against it.
    _apply_memory_limit(payload.get("maxMemoryBytes"))
    action = payload.get("action")
    max_output_bytes = _read_max_output_bytes(payload.get("maxOutputBytes"))
    if action == "quarantine_archive":
        archive = Path(payload["archivePath"])
        name_lower = str(payload.get("filename", archive.name)).lower()
        if name_lower.endswith(".zip"):
            result = _quarantine_zip(archive, max_output_bytes)
        else:
            result = _quarantine_tar(archive, max_output_bytes)
    elif action == "quarantine_github":
        result = _quarantine_github(payload["repoUrl"], payload.get("token"), max_output_bytes)
    else:
        raise ValueError(f"Unknown quarantine action: {action}")
    # Streamed: a second full copy of the result is never held.
    json.dump(result, sys.stdout, ensure_ascii=False)
    return 0


# Written as is when even the error line cannot be built.
_MEMORY_ERROR_JSON = '{"error": "MemoryError: the import exceeds the memory limit of this run."}'

if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # The failed run's frames still hold its data: free them before the error line is built.
        traceback.clear_frames(exc.__traceback__)
        try:
            message = (
                _MEMORY_ERROR_JSON
                if isinstance(exc, MemoryError)
                else json.dumps({"error": f"{type(exc).__name__}: {exc}"})
            )
        except MemoryError:
            message = _MEMORY_ERROR_JSON
        # A result that failed part-way may already be on stdout: the error starts its own line, so the
        # server can still read it. JSON allows the leading newline when nothing was written before.
        sys.stdout.write("\n" + message)
        sys.exit(1)
