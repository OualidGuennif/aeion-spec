#!/usr/bin/env python3
# Spec: knowledge/components/aeion-engine.md
"""Python-side security & AxiomSpec 0.3 / OpenShell / LiteLLM contract verification."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_VENV_CANDIDATE = ROOT / ".venv" / "bin" / "python"
VENV_PY = _VENV_CANDIDATE if _VENV_CANDIDATE.is_file() else Path(sys.executable)
QUARANTINE_PY = ROOT / "app" / "openshell" / "quarantine.py"
AXIOM03_PY = ROOT / "app" / "axiom03" / "engine.py"


class PlatformPythonTests(unittest.TestCase):
    def _run_py(self, script: Path, payload: dict) -> tuple[int, dict]:
        proc = subprocess.run(
            [str(VENV_PY), str(script)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=False,
        )
        return proc.returncode, json.loads(proc.stdout)

    def test_quarantine_blocks_traversal_and_symlinks_and_scrubs_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "bundle.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("src/index.ts", "const k = 'sk-proj-abcdefghijklmnopqrstuvwxyz1234';\n")
                zf.writestr("../../outside.sh", "rm -rf /\n")
                info = zipfile.ZipInfo("src/sym")
                info.create_system = 3
                info.external_attr = (0o120777 << 16)
                zf.writestr(info, "/etc/passwd")

            code, res = self._run_py(
                QUARANTINE_PY,
                {"action": "quarantine_archive", "archivePath": str(zpath), "filename": "bundle.zip"},
            )
            self.assertEqual(code, 0)
            self.assertEqual(res["fileCount"], 1)
            self.assertGreaterEqual(res["redactedSecretsCount"], 1)
            self.assertNotIn("abcdefghijklmnopqrstuvwxyz", res["files"]["src/index.ts"])
            self.assertTrue(any("outside.sh" in r for r in res["rejectedEntries"]))
            self.assertTrue(any("sym" in r for r in res["rejectedEntries"]))

    def test_quarantine_directory_stops_at_the_file_cap_across_folders(self) -> None:
        # Loaded in-process so the cap can be lowered without writing 15,000 files.
        spec = importlib.util.spec_from_file_location("aeion_quarantine", QUARANTINE_PY)
        quarantine = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(quarantine)
        quarantine.MAX_FILES = 2
        with tempfile.TemporaryDirectory() as tmp:
            for folder in ("a", "b", "c"):
                (Path(tmp) / folder).mkdir()
                for name in ("one.txt", "two.txt"):
                    (Path(tmp) / folder / name).write_text(f"{folder}/{name}\n")
            os.symlink(Path(tmp) / "a" / "one.txt", Path(tmp) / "a" / "link.txt")
            res = quarantine._quarantine_directory(Path(tmp))
        self.assertEqual(res["fileCount"], 2)
        self.assertIn("a/link.txt: symlink rejected", res["rejectedEntries"])

    def _load_quarantine(self):
        spec = importlib.util.spec_from_file_location("aeion_quarantine", QUARANTINE_PY)
        quarantine = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(quarantine)
        return quarantine

    def _write_text_zip(self, tmp: str, count: int) -> Path:
        zpath = Path(tmp) / "texts.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            for i in range(count):
                zf.writestr(f"src/file{i}.txt", "line of plain text\n" * 50)
        return zpath

    def test_quarantine_stops_past_the_output_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zpath = self._write_text_zip(tmp, 20)
            payload = {"action": "quarantine_archive", "archivePath": str(zpath), "filename": "texts.zip"}
            # Twenty files of about 950 bytes each pass a 4,000-byte limit.
            code, res = self._run_py(QUARANTINE_PY, {**payload, "maxOutputBytes": 4_000})
            self.assertEqual(code, 1)
            self.assertIn("text limit for this session", res["error"])
            self.assertNotIn("files", res)

            code, res = self._run_py(QUARANTINE_PY, {**payload, "maxOutputBytes": 1024 * 1024})
            self.assertEqual(code, 0)
            self.assertEqual(res["fileCount"], 20)

    def test_quarantine_refuses_an_invalid_output_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zpath = self._write_text_zip(tmp, 1)
            payload = {"action": "quarantine_archive", "archivePath": str(zpath), "filename": "texts.zip"}
            for bad in (0, -1, "1000", True, 1.5):
                code, res = self._run_py(QUARANTINE_PY, {**payload, "maxOutputBytes": bad})
                self.assertEqual(code, 1, bad)
                self.assertIn("maxOutputBytes", res["error"])

    def test_entry_output_bytes_match_the_written_json(self) -> None:
        quarantine = self._load_quarantine()
        controls = "".join(chr(c) for c in range(0x20))
        cases = [
            ("plain.txt", "hello"),
            ('dir/"quoted"\\name.txt', 'say "hi" \\ back\\slash'),
            ("ctl\tname\n.txt", controls * 3),
            ("ünïcödé/日本.txt", "naïve café — 日本語   \x7f"),
            ("astral/🎉.txt", "emoji 🎉🚀 and 𝔘𝔫𝔦𝔠𝔬𝔡𝔢 " + controls),
            ("empty.txt", ""),
        ]
        for key, value in cases:
            expected = (
                len(json.dumps(key, ensure_ascii=False).encode())
                + len(json.dumps(value, ensure_ascii=False).encode())
                + 4
            )
            actual = quarantine._entry_output_bytes(key, value, len(value.encode()))
            self.assertEqual(actual, expected, key)
        # The per-entry counts add up to at least the written result's "files" object.
        files = dict(cases)
        written = len(json.dumps({"files": files}, ensure_ascii=False).encode())
        counted = sum(quarantine._entry_output_bytes(k, v, len(v.encode())) for k, v in cases)
        self.assertGreaterEqual(counted + len('{"files": {}}'), written)

    def test_rejected_entries_are_bounded_as_they_are_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "unsafe.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                for i in range(150):
                    zf.writestr(f"../{'n' * 1000}{i}.txt", "x")
                zf.writestr("src/kept.txt", "kept\n")
            code, res = self._run_py(
                QUARANTINE_PY,
                {"action": "quarantine_archive", "archivePath": str(zpath), "filename": "unsafe.zip"},
            )
        self.assertEqual(code, 0)
        self.assertEqual(res["fileCount"], 1)
        self.assertEqual(len(res["rejectedEntries"]), 100)
        self.assertTrue(all(len(entry) <= 300 for entry in res["rejectedEntries"]))
        # The list never grows past the cap, whatever the number of rejections.
        quarantine = self._load_quarantine()
        rejected: list[str] = []
        for i in range(1000):
            quarantine._reject(rejected, "p" * 5000, f"reason {i}")
        self.assertEqual(len(rejected), 100)
        self.assertTrue(all(len(entry) == 300 for entry in rejected))

    def test_quarantine_tar_stops_at_the_file_cap_without_caching_members(self) -> None:
        quarantine = self._load_quarantine()
        quarantine.MAX_FILES = 3
        cached: list[int] = []
        real_next = quarantine.tarfile.TarFile.next

        def counting_next(tf):
            member = real_next(tf)
            cached.append(len(tf.members))
            return member

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "many.tar.gz"
            with tarfile.open(tpath, "w:gz") as tf:
                for i in range(10):
                    data = f"file {i}\n".encode()
                    info = tarfile.TarInfo(f"src/f{i}.txt")
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
            quarantine.tarfile.TarFile.next = counting_next
            try:
                res = quarantine._quarantine_tar(tpath)
            finally:
                quarantine.tarfile.TarFile.next = real_next
        self.assertEqual(res["fileCount"], 3)
        self.assertEqual(res["rejectedEntries"], ["src/f3.txt: file count limit reached"])
        # One read at open, then the walk read one member past the cap and stopped; at most one
        # member was held at a time.
        self.assertEqual(len(cached), 5)
        self.assertLessEqual(max(cached), 1)

    def test_quarantine_zip_over_the_file_cap_is_refused_before_the_directory_loads(self) -> None:
        quarantine = self._load_quarantine()
        quarantine.MAX_FILES = 3
        with tempfile.TemporaryDirectory() as tmp:
            zpath = self._write_text_zip(tmp, 4)
            real_zipfile = quarantine.zipfile.ZipFile

            def refuse_open(*_args, **_kwargs):
                raise AssertionError("the central directory was loaded")

            quarantine.zipfile.ZipFile = refuse_open
            try:
                with self.assertRaisesRegex(ValueError, "file count limit"):
                    quarantine._quarantine_zip(zpath)
            finally:
                quarantine.zipfile.ZipFile = real_zipfile
            self.assertEqual(quarantine._quarantine_zip(self._write_text_zip(tmp, 3))["fileCount"], 3)

        # Through the helper, with the real limit.
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "empty-many.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                for i in range(15_001):
                    zf.writestr(f"e{i}", b"")
            code, res = self._run_py(
                QUARANTINE_PY,
                {"action": "quarantine_archive", "archivePath": str(zpath), "filename": "empty-many.zip"},
            )
        self.assertEqual(code, 1)
        self.assertIn("file count limit (15000)", res["error"])

    def test_zip_entry_count_reads_the_zip64_record(self) -> None:
        quarantine = self._load_quarantine()
        record = b"PK\x06\x06" + bytes(20) + struct.pack("<QQ", 70_000, 70_000) + bytes(16)
        locator = b"PK\x06\x07" + bytes(16)
        eocd = b"PK\x05\x06" + bytes(4) + struct.pack("<HH", 0xFFFF, 0xFFFF) + bytes(10)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zip64.zip"
            path.write_bytes(b"\0" * 64 + record + locator + eocd)
            self.assertEqual(quarantine._zip_declared_entries(path), 70_000)
            # A file without the record is left to zipfile, which refuses it.
            path.write_bytes(b"not an archive")
            self.assertEqual(quarantine._zip_declared_entries(path), 0)

    def test_quarantine_memory_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            small = self._write_text_zip(tmp, 2)
            payload = {"action": "quarantine_archive", "archivePath": str(small), "filename": "texts.zip"}
            code, res = self._run_py(QUARANTINE_PY, {**payload, "maxMemoryBytes": 64 * 1024 * 1024})
            self.assertEqual(code, 0)
            self.assertEqual(res["fileCount"], 2)
            code, res = self._run_py(QUARANTINE_PY, {**payload, "maxMemoryBytes": None})
            self.assertEqual(code, 0)
            for bad in (0, -1, "1000", True, 1.5):
                code, res = self._run_py(QUARANTINE_PY, {**payload, "maxMemoryBytes": bad})
                self.assertEqual(code, 1, bad)
                self.assertIn("maxMemoryBytes", res["error"])

            # About 45 MB of text against a 32 MiB data segment: the kernel refuses the memory, and
            # the run still ends in its error line.
            big = Path(tmp) / "big.zip"
            with zipfile.ZipFile(big, "w", zipfile.ZIP_DEFLATED) as zf:
                for i in range(24):
                    zf.writestr(f"src/f{i}.txt", os.urandom(950_000).hex())
            code, res = self._run_py(
                QUARANTINE_PY,
                {"action": "quarantine_archive", "archivePath": str(big), "filename": "big.zip",
                 "maxMemoryBytes": 32 * 1024 * 1024},
            )
            self.assertEqual(code, 1)
            self.assertIn("MemoryError", res["error"])
            self.assertNotIn("files", res)

    def test_axiom03_engine_validates_strict_spec_and_rejects_broken_release_bump(self) -> None:
        base_spec = {
            "format": "axiomspec/0.3",
            "profile": "AX-CORE-0.3",
            "release": {"version": "0.1.0", "previous": None, "compatibility": []},
            "project": {
                "id": "PROJECT-001",
                "name": "Test Spec",
                "description": "Strict 0.3",
                "owner": "ACTOR-001",
                "mode": "product",
                "weight_minor_units": 100,
            },
            "actors": [
                {"id": "ACTOR-001", "name": "Owner", "type": "human_role", "binding_status": "verified"},
                {"id": "ACTOR-002", "name": "Agent", "type": "service", "binding_status": "asserted"},
            ],
            "approval": {
                "policy": {
                    "low": {"approvers": 0, "methods": []},
                    "medium": {"approvers": 0, "methods": []},
                    "high": {"approvers": 0, "methods": []},
                    "critical": {"approvers": 0, "methods": []},
                },
                "keys": [],
            },
            "imports": [],
            "exports": ["REQ-100"],
            "sources": [
                {
                    "id": "SRC-001",
                    "type": "user_input",
                    "locator": "aeion-spec://test",
                    "capture_sha256": "0" * 64,
                    "review_state": "reviewed",
                }
            ],
            "environments": [
                {
                    "id": "ENV-001",
                    "title": "Env",
                    "schema": {
                        "type": "object",
                        "properties": {"request_bytes": {"type": "integer", "minimum": 0, "maximum": 10000}},
                        "required": ["request_bytes"],
                        "additionalProperties": False,
                    },
                    "units": [],
                }
            ],
            "flags": [],
            "nodes": [
                {
                    "id": "GOAL-001",
                    "kind": "Goal",
                    "revision": 1,
                    "status": "active",
                    "title": "Deliver safe spec",
                    "owner": "ACTOR-001",
                    "created_by": "ACTOR-001",
                    "source_ids": ["SRC-001"],
                    "data": {"description": "Goal", "success_measure": "All gates pass"},
                },
                {
                    "id": "REQ-100",
                    "kind": "Requirement",
                    "revision": 1,
                    "status": "active",
                    "title": "Validate input",
                    "owner": "ACTOR-001",
                    "created_by": "ACTOR-002",
                    "source_ids": ["SRC-001"],
                    "data": {
                        "category": "security",
                        "priority": "must",
                        "risk": "high",
                        "verification_mode": "mixed",
                        "pattern": "ubiquitous",
                        "conditions": [],
                        "trigger": None,
                        "feature": None,
                        "subject": "api",
                        "response": "Reject invalid input",
                        "weight_minor": 7500,
                        "flag_id": None,
                    },
                },
                {
                    "id": "CON-100",
                    "kind": "Constraint",
                    "revision": 1,
                    "status": "active",
                    "title": "Boundary",
                    "owner": "ACTOR-001",
                    "created_by": "ACTOR-002",
                    "source_ids": ["SRC-001"],
                    "data": {
                        "classification": {
                            "category": "technical",
                            "explicitness": "explicit",
                            "temporality": "predefined",
                            "strength": "hard",
                        },
                        "scope": "linked",
                        "roles": ["enforcement", "verification"],
                        "representation": "review_protocol",
                        "environment_id": None,
                        "expression": None,
                        "review_protocol": "Fail closed on malformed input",
                        "enforcement_binding_id": None,
                        "effective_from": None,
                        "effective_until": None,
                        "predicate_role": "review",
                    },
                },
                {
                    "id": "SCN-200",
                    "kind": "Scenario",
                    "revision": 1,
                    "status": "active",
                    "title": "Witness",
                    "owner": "ACTOR-001",
                    "created_by": "ACTOR-002",
                    "source_ids": ["SRC-001"],
                    "data": {
                        "intent": "witness",
                        "environment_id": "ENV-001",
                        "given": {"request_bytes": 10},
                        "event": "ok",
                        "expected": "accept",
                        "constraint_expectations": [{"constraint_id": "CON-100", "expected": True}],
                    },
                },
                {
                    "id": "SCN-201",
                    "kind": "Scenario",
                    "revision": 1,
                    "status": "active",
                    "title": "Negative",
                    "owner": "ACTOR-001",
                    "created_by": "ACTOR-002",
                    "source_ids": ["SRC-001"],
                    "data": {
                        "intent": "counterexample",
                        "environment_id": "ENV-001",
                        "given": {"request_bytes": 0},
                        "event": "bad",
                        "expected": "reject",
                        "constraint_expectations": [{"constraint_id": "CON-100", "expected": False}],
                    },
                },
                {
                    "id": "TEST-200",
                    "kind": "TestCase",
                    "revision": 1,
                    "status": "active",
                    "title": "Pos test",
                    "owner": "ACTOR-001",
                    "created_by": "ACTOR-002",
                    "source_ids": ["SRC-001"],
                    "data": {
                        "level": "integration",
                        "oracle": "200 OK",
                        "state": "planned",
                        "runner": "factory",
                        "negative": False,
                        "witness_scenario_ids": ["SCN-200"],
                        "flag_states": [],
                    },
                },
                {
                    "id": "TEST-201",
                    "kind": "TestCase",
                    "revision": 1,
                    "status": "active",
                    "title": "Neg test",
                    "owner": "ACTOR-001",
                    "created_by": "ACTOR-002",
                    "source_ids": ["SRC-001"],
                    "data": {
                        "level": "contract",
                        "oracle": "400 Refusal",
                        "state": "planned",
                        "runner": "factory",
                        "negative": True,
                        "witness_scenario_ids": ["SCN-201"],
                        "flag_states": [],
                    },
                },
            ],
            "edges": [
                {"id": "EDGE-001", "from": "REQ-100", "relation": "satisfies", "to": "GOAL-001", "origin": "declared", "rationale": "t"},
                {"id": "EDGE-002", "from": "CON-100", "relation": "formalizes", "to": "REQ-100", "origin": "declared", "rationale": "t"},
                {"id": "EDGE-003", "from": "SCN-200", "relation": "illustrates", "to": "REQ-100", "origin": "declared", "rationale": "t"},
                {"id": "EDGE-004", "from": "SCN-201", "relation": "illustrates", "to": "REQ-100", "origin": "declared", "rationale": "t"},
                {"id": "EDGE-005", "from": "TEST-200", "relation": "verifies", "to": "REQ-100", "origin": "declared", "rationale": "t"},
                {"id": "EDGE-006", "from": "TEST-201", "relation": "verifies", "to": "REQ-100", "origin": "declared", "rationale": "t"},
            ],
            "bindings": [],
            "context_assets": [],
        }
        code, report = self._run_py(AXIOM03_PY, {"action": "validate_spec", "spec": base_spec})
        self.assertEqual(code, 0)
        self.assertTrue(report["valid"])
        self.assertEqual(len(report["gates"]), 14)

        code2, signed = self._run_py(AXIOM03_PY, {"action": "sign_and_verify", "spec": base_spec})
        self.assertEqual(code2, 0)
        self.assertEqual(signed["verification"]["status"], "pass")


if __name__ == "__main__":
    unittest.main()
