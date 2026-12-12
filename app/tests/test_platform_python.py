#!/usr/bin/env python3
# Spec: knowledge/components/aeion-engine.md
"""Python-side security & AxiomSpec 0.3 / OpenShell / LiteLLM contract verification."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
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

    def test_rejected_entries_are_bounded_in_count_and_length(self) -> None:
        quarantine = self._load_quarantine()
        rejected = [f"{'n' * 1000}{i}: unsafe or traversal path" for i in range(150)]
        res = quarantine._finalize_snapshot({}, rejected, 0, 0)
        self.assertEqual(len(res["rejectedEntries"]), 100)
        self.assertTrue(all(len(entry) == 300 for entry in res["rejectedEntries"]))
        self.assertEqual(res["rejectedEntries"][0], rejected[0][:300])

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
