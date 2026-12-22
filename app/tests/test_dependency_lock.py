#!/usr/bin/env python3
# Spec: knowledge/operations/build-and-test.md
"""The hash-locked Python install: app/requirements.lock covers app/requirements.txt, and every documented
or CI pip install goes through the lock in hash mode."""
from __future__ import annotations

import re
import shlex
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REQUIREMENTS = ROOT / "app" / "requirements.txt"
LOCK = ROOT / "app" / "requirements.lock"
WORKFLOWS = ROOT / ".github" / "workflows"
DOCS = (ROOT / "README.md", ROOT / "knowledge" / "operations" / "build-and-test.md")
REGENERATE = ("regenerate app/requirements.lock as knowledge/operations/build-and-test.md "
              "'Python dependency lock' says")
HASH = re.compile(r"--hash=sha256:([0-9a-f]{64})\b")
PIP_INSTALL = re.compile(r"\bpip3?\s+install\b")
REQUIREMENT_OPTIONS = {"-r", "--requirement"}
# Options of pip install whose value is the next token rather than a package.
VALUE_OPTIONS = REQUIREMENT_OPTIONS | {"--only-binary"}


def normalize(name: str) -> str:
    # PEP 503 project name normalization.
    return re.sub(r"[-_.]+", "-", name).lower()


def direct_pins() -> dict[str, str]:
    pins = {}
    for raw in REQUIREMENTS.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            name, version = line.split("==", 1)
            pins[normalize(name)] = version.strip()
    return pins


def lock_entries() -> tuple[dict[str, tuple[str, list[str]]], list[str], list[str]]:
    """Return ({name: (requirement, hashes)}, duplicate names, top-level option lines), continuations joined."""
    entries, duplicates, options, current = {}, [], [], None
    for raw in LOCK.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if raw[:1].isspace():
            if current is None:
                raise AssertionError(f"continuation line before any requirement: {raw!r}")
            current[1].extend(HASH.findall(line))
            continue
        if line.startswith("-"):
            options.append(line)
            current = None
            continue
        requirement = line.rstrip("\\").split(";", 1)[0].strip()
        current = (requirement, HASH.findall(line))
        name = normalize(re.split(r"[=<>!~ \[]", requirement, maxsplit=1)[0])
        if name in entries:
            duplicates.append(name)
        entries[name] = current
    return entries, duplicates, options


def logical_lines(text: str) -> list[str]:
    """Shell lines with backslash continuations joined, so a wrapped pip install is read whole."""
    return text.replace("\\\n", " ").splitlines()


def pip_install_problems(command: str) -> list[str]:
    """What is wrong with one pip install command: no hash mode, no lock, or a package named as an argument."""
    tokens = shlex.split(command[PIP_INSTALL.search(command).end():], comments=True)
    problems = []
    if "--require-hashes" not in tokens:
        problems.append("no --require-hashes")
    if not any(a in REQUIREMENT_OPTIONS and b == "app/requirements.lock"
               for a, b in zip(tokens, tokens[1:])):
        problems.append("no -r app/requirements.lock")
    for previous, token in zip([""] + tokens, tokens):
        if token in {"&&", "||", ";", "|"}:
            break
        if not token.startswith("-") and previous not in VALUE_OPTIONS:
            problems.append(f"package argument {token!r}")
    return problems


class LockConsistencyTests(unittest.TestCase):
    def test_every_direct_pin_is_locked_at_the_same_version(self):
        entries, _, _ = lock_entries()
        pins = direct_pins()
        self.assertTrue(pins, "app/requirements.txt has no pin")
        for name, version in pins.items():
            with self.subTest(package=name):
                self.assertIn(name, entries, f"{name} is not in the lock: {REGENERATE}")
                self.assertEqual(entries[name][0].split("==", 1)[1], version,
                                 f"{name} differs between requirements.txt and the lock: {REGENERATE}")

    def test_every_locked_requirement_is_exact_hashed_and_unique(self):
        entries, duplicates, _ = lock_entries()
        self.assertEqual(duplicates, [], f"a package is locked twice: {REGENERATE}")
        self.assertGreater(len(entries), len(direct_pins()), f"the lock lacks transitive entries: {REGENERATE}")
        for name, (requirement, hashes) in entries.items():
            with self.subTest(package=name):
                self.assertRegex(requirement, r"^[A-Za-z0-9][A-Za-z0-9._-]*==[^=<>!~*\s]+$",
                                 f"not an exact == pin: {REGENERATE}")
                self.assertTrue(hashes, f"no --hash=sha256: of 64 hex: {REGENERATE}")

    def test_the_lock_records_hashes_cutoff_and_wheels_only(self):
        text = LOCK.read_text()
        header = "\n".join(line for line in text.splitlines()[:5] if line.startswith("#"))
        self.assertIn("--generate-hashes", header, REGENERATE)
        self.assertIn("--exclude-newer", header, REGENERATE)
        _, _, options = lock_entries()
        self.assertTrue(any(re.fullmatch(r"--only-binary[ =]:all:", option) for option in options),
                        f"the lock must carry --only-binary :all: (uv --emit-build-options): {REGENERATE}")


class InstallCommandTests(unittest.TestCase):
    def test_every_workflow_pip_install_uses_the_hashed_lock_only(self):
        workflows = sorted(WORKFLOWS.glob("*.yml"))
        self.assertTrue(workflows)
        found = 0
        for workflow in workflows:
            for line in logical_lines(workflow.read_text()):
                if PIP_INSTALL.search(line):
                    found += 1
                    with self.subTest(workflow=workflow.name, line=line.strip()):
                        self.assertEqual(pip_install_problems(line), [], REGENERATE)
        self.assertGreater(found, 0, "the app-tests job installs its Python dependencies with pip")

    def test_documented_pip_installs_require_hashes(self):
        for doc in DOCS:
            for line in logical_lines(doc.read_text()):
                if PIP_INSTALL.search(line):
                    with self.subTest(doc=doc.name, line=line.strip()):
                        self.assertIn("--require-hashes", line, REGENERATE)

    def test_the_checker_refuses_unlocked_installs(self):
        # The workflow test is only as strong as this parser.
        self.assertEqual(pip_install_problems(
            ".venv/bin/pip install --no-cache-dir --require-hashes --only-binary=:all: -r app/requirements.lock"), [])
        self.assertEqual(pip_install_problems("pip install --require-hashes -r app/requirements.lock fastapi"),
                         ["package argument 'fastapi'"])
        self.assertEqual(pip_install_problems("pip install fastapi==0.163.1"),
                         ["no --require-hashes", "no -r app/requirements.lock", "package argument 'fastapi==0.163.1'"])
        self.assertIn("no -r app/requirements.lock",
                      pip_install_problems("pip install --require-hashes -r app/requirements.txt"))


if __name__ == "__main__":
    unittest.main()
