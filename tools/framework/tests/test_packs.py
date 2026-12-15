#!/usr/bin/env python3
"""Unit and fail-closed security tests for Aeion Packs (aeion-pack/v1) and tools/aeion-pack."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / ".claude/hooks"))
import aeion_packs as packs  # noqa: E402
import aeion_settings as settings  # noqa: E402

CLI = ROOT / "tools/aeion-pack"


class PacksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def copy_packs(self):
        shutil.copytree(ROOT / "packs", self.root / "packs")

    def cli(self, root, *args, env=None):
        base_env = {k: v for k, v in os.environ.items() if k != "AEION_PROFILE"}
        if env:
            base_env.update(env)
        return subprocess.run(
            [sys.executable, str(CLI), "--root", str(root), *args],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env=base_env,
            timeout=30,
        )

    def test_repo_canonical_packs_validate_and_fingerprint(self):
        loaded = packs.validate_all_packs(ROOT, check_repo_refs=True)
        self.assertIn("human-dev", loaded)
        self.assertIn("autonomous-factory", loaded)
        af = loaded["autonomous-factory"]
        self.assertEqual(af["profile_alias"], "factory")
        self.assertRegex(af["pack_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(sorted(af["formulas"]), ["default_critical", "default_standard", "release"])
        # Deterministic SHA across repeated loads.
        self.assertEqual(af["pack_sha256"], packs.load_pack(ROOT, "autonomous-factory")["pack_sha256"])

    def test_cli_list_show_validate_status_on_repo(self):
        res_val = self.cli(ROOT, "validate", "--json")
        self.assertEqual(res_val.returncode, 0, res_val.stderr)
        self.assertTrue(json.loads(res_val.stdout)["ok"])

        res_list = self.cli(ROOT, "list", "--json")
        self.assertEqual(res_list.returncode, 0, res_list.stderr)
        ids = [p["id"] for p in json.loads(res_list.stdout)["packs"]]
        self.assertEqual(ids, ["autonomous-factory", "human-dev"])

        res_show = self.cli(ROOT, "show", "factory", "--json")
        self.assertEqual(res_show.returncode, 0, res_show.stderr)
        self.assertEqual(json.loads(res_show.stdout)["id"], "autonomous-factory")

        res_status = self.cli(ROOT, "status", "--json", env={"AEION_PROFILE": "factory"})
        self.assertEqual(res_status.returncode, 0, res_status.stderr)
        st = json.loads(res_status.stdout)
        self.assertEqual(st["profile"], "factory")
        self.assertEqual(st["pack_id"], "autonomous-factory")

    def test_skill_set_reads_pack_and_fails_closed_on_corruption(self):
        self.copy_packs()
        skills_root = self.root / ".agents/skills"
        for name in ("build", "adopt", "factory-run", "goldfish-spec"):
            (skills_root / name).mkdir(parents=True)
            (skills_root / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")

        fac = settings.skill_set(self.root, "factory")
        self.assertEqual(fac["pack"], "autonomous-factory")
        self.assertIn("factory-run", fac["active"])
        self.assertIn("adopt", fac["muted"])

        # Corrupt the factory pack -> skill_set must fail closed back to human.
        (self.root / "packs/autonomous-factory/pack.toml").write_text('schema = "bad/v0"\n', encoding="utf-8")
        corrupted = settings.skill_set(self.root, "factory")
        self.assertEqual(corrupted["profile"], "human")
        self.assertNotIn("pack", corrupted)
        self.assertIn("factory-run", corrupted["muted"])

    def test_rejects_invalid_schema_and_overlap(self):
        self.copy_packs()
        pfile = self.root / "packs/human-dev/pack.toml"
        pfile.write_text(pfile.read_text(encoding="utf-8").replace('aeion-pack/v1', 'aeion-pack/v99'), encoding="utf-8")
        with self.assertRaisesRegex(packs.PackError, "schema must be"):
            packs.load_pack(self.root, "human-dev")

        # Overlap between include and exclude is refused.
        self.copy_packs_fresh()
        pfile = self.root / "packs/human-dev/pack.toml"
        pfile.write_text(pfile.read_text(encoding="utf-8").replace('exclude = ["factory-run", "goldfish-spec"]', 'exclude = ["build"]'), encoding="utf-8")
        with self.assertRaisesRegex(packs.PackError, "both include and exclude"):
            packs.load_pack(self.root, "human-dev")

    def copy_packs_fresh(self):
        if (self.root / "packs").exists():
            shutil.rmtree(self.root / "packs")
        shutil.copytree(ROOT / "packs", self.root / "packs")

    def test_rejects_symlink_and_path_traversal(self):
        self.copy_packs()
        outside = self.root / "outside.toml"
        outside.write_text((ROOT / "packs/human-dev/pack.toml").read_text(encoding="utf-8"), encoding="utf-8")
        target = self.root / "packs/human-dev/pack.toml"
        target.unlink()
        target.symlink_to(outside)
        with self.assertRaises(packs.PackError):
            packs.load_pack(self.root, "human-dev")

        # Formula path traversal with '..' must be rejected.
        self.copy_packs_fresh()
        af = self.root / "packs/autonomous-factory/pack.toml"
        af.write_text(af.read_text(encoding="utf-8").replace("formulas/standard-pr.toml", "../human-dev/pack.toml"), encoding="utf-8")
        with self.assertRaisesRegex(packs.PackError, "path traversal"):
            packs.load_pack(self.root, "autonomous-factory")

        # Symlink inside formulas/ must be rejected by O_NOFOLLOW.
        self.copy_packs_fresh()
        formula_file = self.root / "packs/autonomous-factory/formulas/standard-pr.toml"
        real_copy = self.root / "external-formula.toml"
        real_copy.write_bytes(formula_file.read_bytes())
        formula_file.unlink()
        formula_file.symlink_to(real_copy)
        with self.assertRaises(packs.PackError):
            packs.load_pack(self.root, "autonomous-factory")

    def test_rejects_oversized_file_role_escalation_and_cyclic_or_weak_formula(self):
        self.copy_packs()
        # File > 64 KiB rejected.
        pfile = self.root / "packs/human-dev/pack.toml"
        pfile.write_text(pfile.read_text(encoding="utf-8") + "\n# " + ("x" * 70_000) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(packs.PackError, "exceeds"):
            packs.load_pack(self.root, "human-dev")

        # Author role cannot allow push to main.
        self.copy_packs_fresh()
        af = self.root / "packs/autonomous-factory/pack.toml"
        af.write_text(af.read_text(encoding="utf-8").replace("can_push_main = false", "can_push_main = true"), encoding="utf-8")
        with self.assertRaisesRegex(packs.PackError, "can_push_main = false"):
            packs.load_pack(self.root, "autonomous-factory")

        # CRITICAL formula missing secops-sentinel must be rejected.
        self.copy_packs_fresh()
        crit = self.root / "packs/autonomous-factory/formulas/critical-pr.toml"
        crit.write_text(crit.read_text(encoding="utf-8").replace('target = "secops-sentinel"', 'target = "other"'), encoding="utf-8")
        with self.assertRaisesRegex(packs.PackError, "secops-sentinel"):
            packs.load_pack(self.root, "autonomous-factory")

        # Formula dependency cycle must be rejected.
        self.copy_packs_fresh()
        std = self.root / "packs/autonomous-factory/formulas/standard-pr.toml"
        std.write_text(
            std.read_text(encoding="utf-8").replace(
                'id = "quarantine_gate"\nkind = "control"',
                'id = "quarantine_gate"\nkind = "control"\nneeds = ["merge_pr"]',
            ),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(packs.PackError, "cycle"):
            packs.load_pack(self.root, "autonomous-factory")

    def edit(self, rel, old, new):
        """Replace one exact snippet in a copied pack file, failing if the snippet is not there once."""
        path = self.root / "packs" / rel
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text.count(old), 1, f"{rel}: {old!r}")
        path.write_text(text.replace(old, new), encoding="utf-8")

    def make_skills(self):
        for name in ("build", "adopt", "factory-run", "goldfish-spec"):
            (self.root / ".agents/skills" / name).mkdir(parents=True)
            (self.root / ".agents/skills" / name / "SKILL.md").write_text(f"---\nname: {name}\n---\n", encoding="utf-8")

    def assert_factory_refused(self, pattern):
        with self.assertRaisesRegex(packs.PackError, pattern):
            packs.load_pack(self.root, "autonomous-factory")

    def test_release_fast_forwards_develop_only_after_a_merge_commit(self):
        # The canonical release keeps develop an ancestor of main, so the fast-forward that follows can succeed.
        release = (ROOT / "packs/autonomous-factory/formulas/release-train.toml").read_text(encoding="utf-8")
        self.assertIn('handler = "sha_locked_merge_commit"', release)
        self.assertNotIn("sha_locked_squash_merge", release)
        self.copy_packs_fresh()
        self.edit("autonomous-factory/formulas/release-train.toml", 'handler = "sha_locked_merge_commit"',
                  'handler = "sha_locked_squash_merge"')
        self.assert_factory_refused("fast-forwards develop.*merge commit")
        # The fast-forward, like the release it syncs, comes after the merge.
        self.copy_packs_fresh()
        self.edit("autonomous-factory/formulas/release-train.toml",
                  'needs = ["publish_release"]\nhandler = "fast_forward_develop"',
                  'needs = ["ci_green"]\nhandler = "fast_forward_develop"')
        self.assert_factory_refused("'ff_develop' .*must depend on the merge step")

    def test_merge_depends_on_every_gate_and_review_and_tiers_match_their_key(self):
        crit = "autonomous-factory/formulas/critical-pr.toml"
        std = "autonomous-factory/formulas/standard-pr.toml"
        cases = [
            # A CRITICAL merge that waits for the Codex review only, with the SecOps review still in the formula.
            (crit, 'needs = ["codex_review", "secops_review"]', 'needs = ["codex_review"]',
             "CRITICAL merge step 'merge_pr' must depend on a zero-tool secops-sentinel review"),
            (crit, 'needs = ["codex_review", "secops_review"]', 'needs = ["secops_review"]',
             "must depend on a read-only codex:gpt-6.2-sol review"),
            # A merge started before CI, with the CI gate still present in the formula.
            (std, 'needs = ["codex_review"]\nhandler = "sha_locked_squash_merge"',
             'needs = ["quarantine_gate"]\nhandler = "sha_locked_squash_merge"', "must depend on a wait_ci_green gate"),
            # A gate or a review beside the merge, off its path, would let the merge run while it still blocks.
            (std, 'needs = ["quarantine_gate"]\nhandler = "wait_upstream_dependency"',
             'handler = "wait_upstream_dependency"', "must depend on gate 'quarantine_gate' \\(wait_j14_undraft\\)"),
            (std, 'needs = ["cap_check"]\ntarget = "codex:gpt-6.2-sol"',
             'needs = ["ci_green"]\ntarget = "codex:gpt-6.2-sol"',
             "must depend on gate 'cap_check' \\(check_daily_merge_cap\\)"),
            ("autonomous-factory/formulas/release-train.toml",
             'needs = ["develop_drain_gate"]\nhandler = "check_sensitive_files"', 'handler = "check_sensitive_files"',
             "must depend on gate 'develop_drain_gate' \\(wait_develop_drain\\)"),
            (std, 'description = "SHA-locked squash merge, branch delete, and Paperclip ticket close"\n',
             'description = "SHA-locked squash merge, branch delete, and Paperclip ticket close"\n\n[[steps]]\n'
             'id = "extra_review"\nkind = "work"\nneeds = ["cap_check"]\ntarget = "agy:gemini-4-neon-high"\n'
             'read_only = true\n', "must depend on review 'extra_review'"),
            # A merge under an unknown name, or run by a work step, would skip every gate.
            (std, 'handler = "sha_locked_squash_merge"', 'handler = "merge_now"', "needs a known handler"),
            (std, 'target = "codex:gpt-6.2-sol"', 'target = "codex:gpt-6.2-sol"\nhandler = "sha_locked_squash_merge"',
             "needs a target string and no handler"),
            (std, 'read_only = true', 'read_only = "true"', "field 'read_only' must be a bool"),
            # default_critical holds a CRITICAL formula, never a STANDARD one.
            ("autonomous-factory/pack.toml", 'default_critical = "formulas/critical-pr.toml"',
             'default_critical = "formulas/standard-pr.toml"', "formulas.default_critical must be a CRITICAL formula"),
        ]
        for rel, old, new, pattern in cases:
            with self.subTest(pattern=pattern):
                self.copy_packs_fresh()
                self.edit(rel, old, new)
                self.assert_factory_refused(pattern)

    def test_roles_are_tables_with_typed_guards(self):
        pack = "autonomous-factory/pack.toml"
        reviewer = ('[roles.reviewer]\nharness = "codex"\nfallback = "agy"\nread_only = true\n'
                    'must_differ_from = ["author"]\n')
        cases = [
            # reviewer = false under [roles] is no table, so it carries no read_only guarantee.
            (reviewer, "", "roles.reviewer must be a table",
             ("[roles.author]", "[roles]\nreviewer = false\n\n[roles.author]")),
            (reviewer, reviewer.replace("read_only = true", "read_only = 1"),
             "roles.reviewer must enforce read_only = true", None),
            ("can_merge = false", "can_merge = 0",
             "roles.author must enforce can_push_main = false and can_merge = false", None),
            ('tools = "none"\nread_only = true', 'tools = ["none"]\nread_only = true',
             "roles.secops_sentinel must enforce read_only = true and tools = 'none'", None),
            # A pack with formulas cannot leave a guarded role out.
            (reviewer, "", "must define roles.reviewer", None),
            ('[roles.secops_sentinel]\nrequired_for_tiers = ["CRITICAL"]\ntools = "none"\nread_only = true\n', "",
             "must define roles.secops_sentinel", None),
        ]
        for old, new, pattern, extra in cases:
            with self.subTest(pattern=pattern):
                self.copy_packs_fresh()
                self.edit(pack, old, new)
                if extra:
                    self.edit(pack, *extra)
                self.assert_factory_refused(pattern)

    def test_wrongly_typed_fields_are_refused_and_skill_set_falls_back_to_human(self):
        self.make_skills()
        cases = [
            ("autonomous-factory/pack.toml", 'profile_alias = "factory"', 'profile_alias = ["factory"]',
             "profile_alias"),
            ("autonomous-factory/formulas/standard-pr.toml", 'handler = "wait_ci_green"', 'handler = ["wait_ci_green"]',
             "needs a known handler"),
        ]
        for rel, old, new, pattern in cases:
            with self.subTest(pattern=pattern):
                self.copy_packs_fresh()
                self.edit(rel, old, new)
                self.assert_factory_refused(pattern)
                fallback = settings.skill_set(self.root, "factory")
                self.assertEqual(fallback["profile"], "human")
                self.assertNotIn("pack", fallback)
                self.assertIn("factory-run", fallback["muted"])
        # Whatever the loader raises, the profile falls back to human instead of failing.
        self.copy_packs_fresh()
        for target, name in ((packs, "load_pack"), (packs, "resolve_profile_pack")):
            with self.subTest(raises=name), mock.patch.object(target, name, side_effect=TypeError("unhashable type")):
                fallback = settings.skill_set(self.root, "factory")
                self.assertEqual(fallback["profile"], "human")
                self.assertIn("factory-run", fallback["muted"])
        self.assertEqual(settings.skill_set(self.root, "factory")["pack"], "autonomous-factory")


if __name__ == "__main__":
    unittest.main()
