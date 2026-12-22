#!/usr/bin/env python3
"""The owner's settings: the reader every hook shares, the tools/aeion-settings switch and the
session-start line, against a local stand-in for the aeion-framework readiness probe."""
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / ".claude/hooks"))
import aeion_settings as settings  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_service import Service  # noqa: E402

CLI = ROOT / "tools/aeion-settings"
# Built by concatenation so the template's own code never carries an annotation.
ANNOTATION = "# " + "@req" + " CORE-001\n"


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.service = Service()
        self.addCleanup(self.service.close)
        # The tests set the environment they need; the owner's own address never leaks in.
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("AEION_FRAMEWORK_URL", "AEION_FRAMEWORK_SNAPSHOT", "AEION_FRAMEWORK_TOKEN", "AEION_PROFILE")}
        patcher = patch.dict(os.environ, clean, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, text):
        (self.root / ".aeion").mkdir(exist_ok=True)
        (self.root / settings.SETTINGS).write_text(text, encoding="utf-8")

    def cli(self, *args, env=None):
        environment = {k: v for k, v in os.environ.items()
                       if k not in ("AEION_FRAMEWORK_URL", "AEION_FRAMEWORK_SNAPSHOT", "AEION_FRAMEWORK_TOKEN", "AEION_PROFILE")}
        return subprocess.run([sys.executable, str(CLI), "--root", str(self.root), *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env={**environment, **(env or {})}, timeout=30)

    # The reader.
    def test_a_missing_file_is_empty_and_valid(self):
        self.assertEqual(settings.load(self.root), ({}, None))
        self.assertEqual(settings.doc_gate(self.root), ("enforce", None))
        self.assertEqual(settings.framework(self.root), (None, None, None))

    def test_an_unreadable_file_fails_closed(self):
        for text in ("{", "[]", "\"warn\""):
            self.write(text)
            mode, problem = settings.doc_gate(self.root)
            self.assertEqual(mode, "enforce")
            self.assertIn(settings.SETTINGS, problem)
            url, _, problem = settings.framework(self.root)
            self.assertIsNone(url)
            self.assertIn("framework mode is off", problem)

    def test_the_gate_takes_only_its_three_modes(self):
        for mode in settings.GATES:
            self.write(json.dumps({"doc_gate": mode}))
            self.assertEqual(settings.doc_gate(self.root), (mode, None))
        for mode in ("OFF", "", None, 0, "disabled"):
            self.write(json.dumps({"doc_gate": mode}))
            gate, problem = settings.doc_gate(self.root)
            self.assertEqual(gate, "enforce", mode)
            self.assertIn("the gate enforces", problem)

    def test_an_address_is_an_http_url_without_secrets(self):
        for url in ("http://127.0.0.1:8787", "http://[::1]:8787", "https://axiom.example.invalid/base", " http://h:1/ "):
            self.assertIsNone(settings.address_problem(url), url)
        for url in ("", " ", None, 7, "ftp://h", "h:8787", "http://", "http://u:p@h", "http://u@h", "http://h/?a=1",
                    "http://h/#x", "http://h/" + "a" * 2048, "file:///etc/hosts", "javascript:alert(1)"):
            self.assertIsNotNone(settings.address_problem(url), url)

    def test_a_malformed_address_is_refused_without_a_traceback(self):
        for address in ("http://[::1", "http://[invalid]/"):
            with self.subTest(address=address):
                result = self.cli("framework", address)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("refused", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.service.seen, [])
                self.assertFalse((self.root / settings.SETTINGS).exists())
                self.write(json.dumps({"framework": address}))
                url, source, problem = settings.framework(self.root)
                self.assertEqual((url, source), (None, "file"))
                self.assertIsNotNone(problem)
                (self.root / settings.SETTINGS).unlink()
                result = self.cli(env={"AEION_FRAMEWORK_URL": address})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("framework: off (AEION_FRAMEWORK_URL:", result.stdout)
                self.assertNotIn("Traceback", result.stderr)

    def test_the_address_is_the_switch(self):
        self.write(json.dumps({"framework": "http://127.0.0.1:8787/"}))
        self.assertEqual(settings.framework(self.root), ("http://127.0.0.1:8787", "file", None))
        self.write(json.dumps({"framework": "http://u:p@h"}))
        url, source, problem = settings.framework(self.root)
        self.assertEqual((url, source), (None, "file"))
        self.assertIn("credentials", problem)

    def test_the_environment_wins_over_the_file(self):
        self.write(json.dumps({"framework": "http://127.0.0.1:1"}))
        with patch.dict(os.environ, {"AEION_FRAMEWORK_URL": "http://10.0.0.2:8787/"}):
            self.assertEqual(settings.framework(self.root), ("http://10.0.0.2:8787", "env", None))
        with patch.dict(os.environ, {"AEION_FRAMEWORK_URL": "nope"}):
            url, source, problem = settings.framework(self.root)
            self.assertEqual((url, source), (None, "env"))
            self.assertIn("AEION_FRAMEWORK_URL", problem)

    def test_framework_snapshot_validation_precedence_and_cli(self):
        digest = "a" * 64
        other = "b" * 64
        self.assertEqual(settings.framework_snapshot(self.root), ("current", None, None))
        self.write(json.dumps({"framework": self.service.url, "framework_snapshot": digest}))
        self.assertEqual(settings.framework_snapshot(self.root), (digest, "file", None))
        with patch.dict(os.environ, {"AEION_FRAMEWORK_SNAPSHOT": other}):
            self.assertEqual(settings.framework_snapshot(self.root), (other, "env", None))
        with patch.dict(os.environ, {"AEION_FRAMEWORK_SNAPSHOT": "latest"}):
            snap, source, problem = settings.framework_snapshot(self.root)
            self.assertEqual((snap, source), (None, "env"))
            self.assertIn("AEION_FRAMEWORK_SNAPSHOT", problem)
        # CLI saves validated --snapshot, rejects malformed ones, and clears it on `framework off`.
        bad = self.cli("framework", self.service.url, "--snapshot", "not-hex")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("refused snapshot", bad.stderr)
        ok = self.cli("framework", self.service.url, "--snapshot", other)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        shown = self.cli()
        self.assertIn(f"framework snapshot: {other}", shown.stdout)
        self.assertEqual(self.cli("framework", "off").returncode, 0)
        self.assertEqual(settings.framework_snapshot(self.root), ("current", None, None))

    def test_the_supported_range(self):
        for version in ("1.1.0", "1.1.9", "1.9.0", "1.1.9-rc1", "1.2"):
            self.assertTrue(settings.supported(version), version)
        for version in ("1.0.9", "0.3.0", "2.0.0", "10.1.0", "", "x", "1", None):
            self.assertFalse(settings.supported(version), version)

    # The readiness probe.
    def test_a_ready_supported_service(self):
        self.assertEqual(settings.health(self.service.url), (settings.TESTED, None))

    def test_a_service_that_is_not_ready_or_too_old_or_absent(self):
        self.service.set("/health/ready", 503, {"code": "NOT_READY", "detail": "starting"})
        self.assertIn("503", settings.health(self.service.url)[1])
        self.service.set("/health/ready", 200, {"status": "ready", "version": "1.0.4"})
        version, problem = settings.health(self.service.url)
        self.assertIsNone(version)
        self.assertIn(f"tested {settings.TESTED}", problem)
        self.service.set("/health/ready", 200, ["not", "an", "object"])
        self.assertIsNone(settings.health(self.service.url)[0])
        version, problem = settings.health("http://127.0.0.1:9")
        self.assertIsNone(version)
        self.assertIn("unreachable", problem)

    def test_the_token_travels_only_in_the_header(self):
        settings.health(self.service.url)
        self.assertIsNone(self.service.seen[-1][1])
        with patch.dict(os.environ, {"AEION_FRAMEWORK_TOKEN": "t0ken"}):
            settings.health(self.service.url)
        self.assertEqual(self.service.seen[-1], ("/health/ready", "Bearer t0ken"))

    def test_a_redirect_is_never_followed(self):
        # A redirect would carry the token to wherever it points, another host or plain http included.
        self.service.set("/health/ready", 302, "", {"Location": self.service.url + "/elsewhere"})
        self.service.set("/elsewhere", 200, {"status": "ready", "version": settings.TESTED})
        with patch.dict(os.environ, {"AEION_FRAMEWORK_TOKEN": "t0ken"}):
            version, problem = settings.health(self.service.url)
        self.assertIsNone(version)
        self.assertIn("answered 302", problem)
        self.assertEqual([path for path, _ in self.service.seen], ["/health/ready"])

    def test_the_token_goes_only_over_https_or_to_this_machine(self):
        with patch.dict(os.environ, {"AEION_FRAMEWORK_TOKEN": "t0ken"}):
            for url in ("http://axiom.example:8000", "http://10.0.0.2"):
                version, problem = settings.health(url)
                self.assertIsNone(version)
                self.assertIn("AEION_FRAMEWORK_TOKEN is sent only over https", problem)
        for url in ("https://axiom.example", "http://localhost:8000", "http://[::1]:8000", self.service.url):
            self.assertTrue(settings.token_allowed(url), url)
        self.assertEqual(self.service.seen, [])

    def test_this_machine_is_never_reached_through_a_proxy(self):
        # A proxy would get the token in clear text and answer as if it were the service.
        proxy = Service()
        self.addCleanup(proxy.close)
        # A fresh process, as a hook is: urllib reads the proxy variables when the opener is built.
        env = {k: v for k, v in os.environ.items() if k.lower() != "no_proxy"}
        env.update({"AEION_FRAMEWORK_TOKEN": "t0ken", "http_proxy": proxy.url, "HTTP_PROXY": proxy.url})
        probe = ("import sys; sys.path.insert(0, sys.argv[1]); import aeion_settings as s; "
                 "print(s.health(sys.argv[2])); print(s.health(sys.argv[3]))")
        done = subprocess.run([sys.executable, "-c", probe, str(ROOT / ".claude/hooks"), "http://127.0.0.1:9",
                               self.service.url], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("unreachable", done.stdout.splitlines()[0])
        self.assertEqual(done.stdout.splitlines()[1], repr((settings.TESTED, None)))
        self.assertEqual(proxy.seen, [])
        self.assertEqual(self.service.seen, [("/health/ready", "Bearer t0ken")])

    def test_an_address_that_http_cannot_use_is_unreachable_never_a_crash(self):
        self.assertIn("port", settings.address_problem("http://127.0.0.1:87a7"))
        self.assertIn("port", settings.address_problem("http://127.0.0.1:99999"))
        self.assertIn("unreachable", settings.health("http://127.0.0.1:87a7")[1])
        # A port that answers something other than HTTP, then an error status whose body breaks.
        for reply, expected in ((b"hello, not http\r\n\r\n", "unreachable"),
                                (b"HTTP/1.1 503 Service Unavailable\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n", "503")):
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            self.addCleanup(listener.close)

            def answer(listener=listener, reply=reply):
                connection, _ = listener.accept()
                with connection:
                    connection.recv(1024)
                    connection.sendall(reply)
            threading.Thread(target=answer, daemon=True).start()
            version, problem = settings.health(f"http://127.0.0.1:{listener.getsockname()[1]}")
            self.assertIsNone(version)
            self.assertIn(expected, problem)

    def test_the_probe_is_remembered_ten_minutes_per_address(self):
        self.assertEqual(settings.cached_health(self.root, self.service.url, now=1000), (settings.TESTED, None))
        self.assertEqual(settings.cached_health(self.root, self.service.url, now=1000 + settings.HEALTH_SECONDS - 1),
                         (settings.TESTED, None))
        self.assertEqual(len(self.service.seen), 1)
        settings.cached_health(self.root, self.service.url, now=1000 + settings.HEALTH_SECONDS)
        self.assertEqual(len(self.service.seen), 2)
        # Another address, or a clock that went back, asks again.
        settings.cached_health(self.root, self.service.url + "/", now=1000 + settings.HEALTH_SECONDS)
        settings.cached_health(self.root, self.service.url, now=10)
        self.assertEqual(len(self.service.seen), 4)
        (self.root / settings.HEALTH_CACHE).write_text("{", encoding="utf-8")
        self.assertEqual(settings.cached_health(self.root, self.service.url, now=1000), (settings.TESTED, None))

    # The @req hint.
    def test_every_annotation_form_the_framework_reads(self):
        mark = "@" + "req"
        cases = {f"# {mark} REQ-005 REQ-006 REQ-009\n": ["REQ-005", "REQ-006", "REQ-009"],
                 f"// {mark}: REQ-005\n": ["REQ-005"], f"# {mark}(REQ-005, REQ-006)\n# REQ-007\n": ["REQ-005", "REQ-006"],
                 f"# {mark} REQ-005 and REQ-006\n": ["REQ-005"], f"# {mark} A_B-123456 A-1234567\n": ["A_B-123456"],
                 f"# {mark}uired X-001\n": [], f"# {mark}\n# REQ-001\n": [], f"# {mark} req-001\n": [],
                 f"# {mark} REQ-001\n# {mark} REQ-001 REQ-002\n": ["REQ-001", "REQ-002"]}
        for text, ids in cases.items():
            self.assertEqual(settings.req_ids(text), ids, text)

    def test_annotations_are_found_in_code_only(self):
        for git in (False, True):
            with self.subTest(git=git), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / "notes.md").write_text(ANNOTATION)
                (root / "skills/x").mkdir(parents=True)
                (root / "skills/x/run.py").write_text(ANNOTATION)
                (root / "src").mkdir()
                (root / "src/app.py").write_text("x = 1  # @req is a word here\n")
                self.track(root, git)
                self.assertFalse(settings.annotated(root))
                (root / "src/app.py").write_text(ANNOTATION)
                self.track(root, git)
                self.assertTrue(settings.annotated(root))

    @staticmethod
    def track(root, git):
        if git:
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)

    # The switch.
    def test_show_names_each_setting_and_its_source(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0)
        self.assertIn("doc gate: enforce", result.stdout)
        self.assertIn("framework: off (no API address", result.stdout)
        result = self.cli(env={"AEION_FRAMEWORK_URL": "http://10.0.0.2:8787"})
        self.assertIn("framework: on → http://10.0.0.2:8787 (from AEION_FRAMEWORK_URL)", result.stdout)

    def test_the_gate_is_saved_beside_other_settings(self):
        self.write(json.dumps({"framework": "http://127.0.0.1:8787"}))
        result = self.cli("doc-gate", "warn")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.root / settings.SETTINGS).read_text()),
                         {"doc_gate": "warn", "framework": "http://127.0.0.1:8787"})
        self.assertEqual(stat.S_IMODE((self.root / settings.SETTINGS).stat().st_mode), 0o644)
        self.assertEqual(self.cli("doc-gate", "never").returncode, 2)
        self.assertEqual(sorted(p.name for p in (self.root / ".aeion").iterdir()), ["settings.json"])

    def test_connect_saves_a_ready_service_and_prints_the_mcp_line(self):
        result = self.cli("framework", self.service.url + "/")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.root / settings.SETTINGS).read_text()), {"framework": self.service.url})
        self.assertIn(f"aeion-framework {settings.TESTED}, ready", result.stdout)
        self.assertIn(f"claude mcp add --transport http aeion-axiom {self.service.url}/mcp/ --scope local", result.stdout)
        result = self.cli("framework", "off")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads((self.root / settings.SETTINGS).read_text()), {})

    def test_connect_forgets_a_probe_cached_while_the_service_was_down(self):
        (self.root / ".aeion").mkdir()
        (self.root / settings.HEALTH_CACHE).write_text(json.dumps(
            {"url": self.service.url, "at": time.time(), "version": None, "problem": "unreachable"}), encoding="utf-8")
        self.assertEqual(self.cli("framework", self.service.url).returncode, 0)
        self.assertEqual(settings.cached_health(self.root, self.service.url), (settings.TESTED, None))

    def test_connect_refuses_and_saves_nothing(self):
        self.service.set("/health/ready", 200, {"status": "ready", "version": "0.3.0"})
        for args in ((self.service.url,), ("http://127.0.0.1:9",), ("http://u:p@127.0.0.1:1",), ("ftp://h",)):
            result = self.cli("framework", *args)
            self.assertEqual(result.returncode, 1, args)
            self.assertIn("refused", result.stderr)
            self.assertFalse((self.root / settings.SETTINGS).exists(), args)
        # Without a terminal, no address is ever guessed.
        result = self.cli("framework")
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.root / settings.SETTINGS).exists())

    def test_session_start_names_a_ready_service(self):
        repo = self.root / "repo"
        for rel in (".claude/hooks/session-start.py", ".claude/hooks/project_files.py", ".claude/hooks/aeion_settings.py",
                    ".claude/hooks/handovers.py", "tools/repo-health/repo-health"):
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, repo / rel)
        (repo / ".aeion").mkdir()
        (repo / settings.SETTINGS).write_text(json.dumps({"framework": self.service.url, "doc_gate": "off"}))
        environment = {k: v for k, v in os.environ.items() if k not in ("AEION_FRAMEWORK_URL", "AEION_FRAMEWORK_TOKEN")}
        result = subprocess.run([sys.executable, str(repo / ".claude/hooks/session-start.py")], capture_output=True,
                                text=True, cwd=repo, env=environment, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"doc gate: off; framework: on → {self.service.url} (aeion-framework {settings.TESTED}, ready)",
                      result.stdout)

    # The execution profile (human vs factory).
    def test_profile_defaults_to_human_and_fails_closed(self):
        self.assertEqual(settings.profile(self.root), ("human", None, None))
        for bad in ("FACTORY", "", 0, "auto"):
            self.write(json.dumps({"profile": bad}))
            mode, source, problem = settings.profile(self.root)
            self.assertEqual((mode, source), ("human", "file"), bad)
            self.assertIn("profile is human", problem)
        with patch.dict(os.environ, {"AEION_PROFILE": "invalid"}):
            mode, source, problem = settings.profile(self.root)
            self.assertEqual((mode, source), ("human", "env"))
            self.assertIn("AEION_PROFILE", problem)

    def test_profile_switch_and_env_override(self):
        result = self.cli("--profile", "factory")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.root / settings.SETTINGS).read_text()), {"profile": "factory"})
        self.assertEqual(settings.profile(self.root), ("factory", "file", None))
        # Env overrides the saved file without modifying it.
        with patch.dict(os.environ, {"AEION_PROFILE": "human"}):
            self.assertEqual(settings.profile(self.root), ("human", "env", None))
        # Subcommand form also works and cannot be combined with --profile.
        self.assertEqual(self.cli("--profile", "factory", "skills").returncode, 2)
        self.assertEqual(self.cli("profile", "human").returncode, 0)
        self.assertEqual(settings.profile(self.root), ("human", "file", None))
        # Show names profile and its source.
        shown = self.cli(env={"AEION_PROFILE": "factory"})
        self.assertEqual(shown.returncode, 0)
        self.assertIn("profile: factory (from AEION_PROFILE)", shown.stdout)

    def test_skill_set_switches_between_human_and_factory(self):
        skills_root = self.root / ".agents/skills"
        for name in ("build", "debug", "adopt", "retro", "factory-run", "goldfish-spec"):
            (skills_root / name).mkdir(parents=True)
            (skills_root / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Use when testing.\n---\n")
        human = settings.skill_set(self.root, "human")
        self.assertEqual(human["profile"], "human")
        self.assertIn("adopt", human["active"])
        self.assertIn("retro", human["active"])
        self.assertEqual(human["muted"], ["factory-run", "goldfish-spec"])
        factory = settings.skill_set(self.root, "factory")
        self.assertEqual(factory["profile"], "factory")
        self.assertIn("factory-run", factory["active"])
        self.assertIn("goldfish-spec", factory["active"])
        self.assertEqual(factory["muted"], ["adopt", "retro"])
        # CLI skills --json reflects active profile.
        self.cli("--profile", "factory")
        out = self.cli("skills", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        parsed = json.loads(out.stdout)
        self.assertEqual(parsed["profile"], "factory")
        self.assertIn("goldfish-spec", parsed["active"])
        self.assertIn("adopt", parsed["muted"])

    def test_session_start_reports_factory_profile(self):
        repo = self.root / "repo-factory"
        for rel in (".claude/hooks/session-start.py", ".claude/hooks/project_files.py", ".claude/hooks/aeion_settings.py",
                    ".claude/hooks/handovers.py", "tools/repo-health/repo-health"):
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, repo / rel)
        for name in ("adopt", "factory-run", "goldfish-spec"):
            (repo / ".agents/skills" / name).mkdir(parents=True)
            (repo / ".agents/skills" / name / "SKILL.md").write_text("---\nname: x\ndescription: Use when.\n---\n")
        environment = {k: v for k, v in os.environ.items()
                       if k not in ("AEION_FRAMEWORK_URL", "AEION_FRAMEWORK_TOKEN")}
        environment["AEION_PROFILE"] = "factory"
        result = subprocess.run([sys.executable, str(repo / ".claude/hooks/session-start.py")], capture_output=True,
                                text=True, cwd=repo, env=environment, timeout=30,
                                input=json.dumps({"session_id": "factory-s1"}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("profile: factory", result.stdout)
        # The session is told its own receipt: another session's result is never read as its own.
        self.assertIn("headless sign-off (.aeion/sign-off/factory-s1.json, this session's receipt only; "
                      "check: tools/aeion-settings sign-off factory-s1)", result.stdout)
        # And how to run the Stop hook's checks before closing, so the receipt exists while it can still report.
        self.assertIn("before closing run the checks now: tools/aeion-settings sign-off factory-s1 --run; ", result.stdout)
        self.assertLessEqual(len(result.stdout.splitlines()), 25)
        self.assertIn("skip human skills (adopt)", result.stdout)
        # Without a usable id there is no receipt to read, and the line says so instead of naming a shared one.
        for event in ({}, {"session_id": "../s1"}, {"session_id": "x" * 101}):
            unnamed = subprocess.run([sys.executable, str(repo / ".claude/hooks/session-start.py")],
                                     capture_output=True, text=True, cwd=repo, env=environment, timeout=30,
                                     input=json.dumps(event))
            self.assertEqual(unnamed.returncode, 0, unnamed.stderr)
            self.assertIn("headless sign-off (no receipt: this session's id is missing or unusable)", unnamed.stdout)
            self.assertNotIn(".aeion/sign-off/", unnamed.stdout)
            self.assertNotIn("--run", unnamed.stdout)
        # The human profile prints nothing new: no receipt line, and the session id changes nothing.
        environment["AEION_PROFILE"] = "human"
        human = [subprocess.run([sys.executable, str(repo / ".claude/hooks/session-start.py")], capture_output=True,
                                text=True, cwd=repo, env=environment, timeout=30, input=json.dumps(event)).stdout
                 for event in ({"session_id": "factory-s1"}, {})]
        self.assertEqual(human[0], human[1])
        self.assertNotIn("sign-off", human[0])
        self.assertNotIn("factory", human[0])

    def test_sign_off_report_is_one_file_per_usable_session(self):
        self.assertEqual(settings.sign_off_report("factory-s1"), ".aeion/sign-off/factory-s1.json")
        self.assertEqual(settings.sign_off_report("a" * 100), f".aeion/sign-off/{'a' * 100}.json")
        for bad in (None, 7, "", "..", "a/b", "a\\b", "a b", "a.b", "a\n", "a" * 101):
            self.assertIsNone(settings.sign_off_report(bad), bad)

    # The factory receipt reader: current only for the HEAD and working tree its checks saw.
    def repo(self):
        repo = self.root / "repo"
        repo.mkdir()
        (repo / ".gitignore").write_text("build/\n")
        (repo / "a.py").write_text("a = 1\n")
        for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "base"]):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=repo,
                           capture_output=True, check=True)
        return repo

    def receipt(self, repo, name, **fields):
        """A receipt as the latest run of session name writes it: its run id is also in the run marker."""
        run = f"run-{name}-{os.getpid()}"
        data = {"session": name, "status": "pass", **settings.sign_off_inputs(repo, name)[0], "run": run,
                "checked_at": "2026-01-01T00:00:00Z", **fields}
        path = repo / settings.sign_off_report(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        marker = settings.sign_off_run(name)
        self.addCleanup(marker.unlink, missing_ok=True)
        marker.write_text(run + "\n", encoding="utf-8")

    def check(self, repo, *args):
        return subprocess.run([sys.executable, str(CLI), "--root", str(repo), "sign-off", *args], capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=30)

    def test_work_state_is_stable_read_only_and_ignores_aeion_state(self):
        repo = self.repo()
        index = repo / ".git/index"
        # Stat-dirty: a git that refreshed the index would rewrite it.
        os.utime(repo / "a.py", (946684800, 946684800))
        before = (index.read_bytes(), index.stat().st_mtime_ns)
        state = settings.work_state(repo)
        self.assertRegex(state, r"^[0-9a-f]{64}$")
        self.assertEqual(settings.work_state(repo), state)
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)
        # Receipts and other .aeion/ state, and ignored files, are not the work.
        (repo / ".aeion/sign-off").mkdir(parents=True)
        (repo / ".aeion/sign-off/s1.json").write_text("{}")
        (repo / "build").mkdir()
        (repo / "build/out.bin").write_bytes(b"\0")
        self.assertEqual(settings.work_state(repo), state)
        # A tracked change, an untracked file and its content each change it.
        (repo / "a.py").write_text("a = 2\n")
        tracked = settings.work_state(repo)
        self.assertNotEqual(tracked, state)
        (repo / "b.py").write_text("b = 1\n")
        untracked = settings.work_state(repo)
        self.assertNotIn(untracked, (state, tracked))
        (repo / "b.py").write_text("b = 2\n")
        self.assertNotIn(settings.work_state(repo), (state, tracked, untracked))
        # Outside a repository git cannot say: None, which never matches a receipt.
        plain = self.root / "plain"
        plain.mkdir()
        self.assertIsNone(settings.work_state(plain))
        self.assertIsNone(settings.git_head(plain))

    def test_work_state_sees_a_same_size_edit_in_the_index_write_tick(self):
        repo = self.root / "racy"
        repo.mkdir()
        (repo / "f").write_text("aaaa")
        for args in (["init", "-q", "-b", "main"], ["config", "core.trustctime", "false"], ["add", "."],
                     ["commit", "-qm", "base"]):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=repo,
                           capture_output=True, check=True)
        index = repo / ".git/index"
        # One tick for the file and the index: git must treat the entry as racily clean.
        tick = 1_700_000_000_123_456_789
        os.utime(repo / "f", ns=(tick, tick))
        if (repo / "f").stat().st_mtime_ns != tick:
            self.skipTest("the filesystem does not keep nanosecond times")
        subprocess.run(["git", "update-index", "--refresh"], cwd=repo, capture_output=True, check=True)
        os.utime(index, ns=(tick, tick))
        state = settings.work_state(repo)
        self.assertRegex(state, r"^[0-9a-f]{64}$")
        # Same size, same mtime: only the racy-entry check makes git look at the content.
        (repo / "f").write_text("bbbb")
        os.utime(repo / "f", ns=(tick, tick))
        self.assertNotEqual(settings.work_state(repo), state)

    def test_work_state_sees_executable_mode_symlinks_and_staged_changes(self):
        repo = self.repo()
        # 1. Untracked script: flipping executable bit changes the fingerprint even with identical bytes.
        script = repo / "run.sh"
        script.write_text("#!/bin/sh\necho ok\n")
        os.chmod(script, 0o755)
        s_exec = settings.work_state(repo)
        os.chmod(script, 0o644)
        s_nonexec = settings.work_state(repo)
        self.assertNotEqual(s_exec, s_nonexec)
        # 2. Replacing an untracked regular file with a symlink whose target string equals the old bytes changes the fingerprint.
        target = repo / "payload.txt"
        target.write_text("payload.txt")
        entry = repo / "link_or_file"
        entry.write_text("payload.txt")
        s_reg = settings.work_state(repo)
        entry.unlink()
        entry.symlink_to("payload.txt")
        s_link = settings.work_state(repo)
        self.assertNotEqual(s_reg, s_link)
        entry.unlink()
        target.unlink()
        script.unlink()
        # 3. Tracked file mode change is caught even if core.fileMode=false in repo config.
        if os.name == "posix":
            subprocess.run(["git", "config", "core.fileMode", "false"], cwd=repo, check=True)
            s_clean = settings.work_state(repo)
            os.chmod(repo / "a.py", 0o755)
            self.assertNotEqual(settings.work_state(repo), s_clean)
            os.chmod(repo / "a.py", 0o644)
        # 4. Staged-only change (staged in index, then working tree reverted to HEAD) changes the fingerprint.
        s_before_stage = settings.work_state(repo)
        (repo / "a.py").write_text("a = 99\n")
        subprocess.run(["git", "add", "a.py"], cwd=repo, check=True)
        (repo / "a.py").write_text("a = 1\n")
        self.assertNotEqual(settings.work_state(repo), s_before_stage)

    def test_sign_off_check_passes_only_a_current_pass_of_this_session(self):
        repo = self.repo()
        self.receipt(repo, "s1")
        current = self.check(repo, "s1")
        self.assertEqual(current.returncode, 0, current.stderr)
        self.assertIn("sign-off: pass, current (.aeion/sign-off/s1.json", current.stdout)
        as_json = json.loads(self.check(repo, "s1", "--json").stdout)
        self.assertEqual(as_json, {"session": "s1", "receipt": ".aeion/sign-off/s1.json", "current": True,
                                   "reason": None})
        # Writing the receipt itself never makes it stale, nor does reading it.
        self.assertEqual(self.check(repo, "s1").returncode, 0)
        # An untracked file changes the tree; removing it restores the state the receipt names.
        (repo / "new.py").write_text("x = 1\n")
        stale = self.check(repo, "s1")
        self.assertEqual((stale.returncode, stale.stdout.strip()),
                         (1, "sign-off: not current: stale: tree changed (.aeion/sign-off/s1.json)"))
        (repo / "new.py").unlink()
        self.assertEqual(self.check(repo, "s1").returncode, 0)
        # A new commit moves HEAD even when the tree it leaves is the same.
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                        "--allow-empty", "-m", "next"], cwd=repo, capture_output=True, check=True)
        moved = self.check(repo, "s1", "--json")
        self.assertEqual(moved.returncode, 1)
        self.assertEqual(json.loads(moved.stdout)["reason"], "stale: HEAD moved")

    def edits(self, session, *paths):
        """Record paths in the session's edited-files log, as the edit hooks do; removed after the test."""
        log = settings.edited_log(session)
        self.addCleanup(log.unlink, missing_ok=True)
        with log.open("a") as stream:
            stream.write("".join(f"{path}\n" for path in paths))

    def test_the_edited_log_is_one_path_for_every_writer_and_the_reader(self):
        session = f"log-{os.getpid()}"
        self.assertEqual(settings.edited_log(session), Path(tempfile.gettempdir()) / f"claude-edited-{session}")
        self.assertEqual(settings.edited_files(session), set())
        self.edits(session, "b.py", "a.py", "a.py")
        self.assertEqual(settings.edited_files(session), {"a.py", "b.py"})
        # after-edit.py and the shared adapter write it under the name the reader builds.
        for writer in (ROOT / ".claude/hooks/after-edit.py", ROOT / "tools/agents/hook.py"):
            self.assertIn("claude-edited-{session}", writer.read_text(encoding="utf-8"), writer)

    def test_a_receipt_is_stale_once_its_edits_or_its_base_move(self):
        repo = self.repo()
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                        "--allow-empty", "-m", "next"], cwd=repo, capture_output=True, check=True)
        session = f"inputs-{os.getpid()}"
        self.edits(session, "README.md")
        inputs, edited = settings.sign_off_inputs(repo, session)
        self.assertEqual(edited, {"README.md"})
        self.assertEqual(inputs["base"], settings.git_head(repo))
        self.receipt(repo, session)
        self.assertEqual(self.check(repo, session).returncode, 0)
        # The base ref moves: develop, found before main, left HEAD one commit earlier.
        subprocess.run(["git", "branch", "develop", "HEAD~1"], cwd=repo, capture_output=True, check=True)
        moved = self.check(repo, session)
        self.assertEqual((moved.returncode, moved.stdout.strip()),
                         (1, f"sign-off: not current: stale: base moved ({settings.sign_off_report(session)})"))
        subprocess.run(["git", "branch", "-D", "develop"], cwd=repo, capture_output=True, check=True)
        self.assertEqual(self.check(repo, session).returncode, 0)
        # The edits grow with no change to HEAD or the tree: the check would see another file.
        self.edits(session, "a.py")
        grown = self.check(repo, session, "--json")
        self.assertEqual(grown.returncode, 1)
        self.assertEqual(json.loads(grown.stdout)["reason"], "stale: edited files changed")

    def test_a_receipt_counts_only_for_the_latest_run_of_its_session(self):
        repo = self.repo()
        session = f"marker-{os.getpid()}"
        marker = settings.sign_off_run(session)
        self.assertEqual(marker, Path(tempfile.gettempdir()) / f"claude-signoff-run-{session}")
        # Never the path of a session's seen log, whatever the other session's id.
        self.assertFalse(marker.name.startswith("claude-sign-off-"))
        self.receipt(repo, session)
        self.assertEqual(self.check(repo, session).returncode, 0)
        expected = (1, f"sign-off: not current: stale: not the latest check ({settings.sign_off_report(session)})")
        # A later run moved the marker: this pass is not its verdict.
        marker.write_text("another-run\n", encoding="utf-8")
        other = self.check(repo, session)
        self.assertEqual((other.returncode, other.stdout.strip()), expected)
        # No marker, or an empty one, names no run: never a pass.
        marker.unlink()
        gone = self.check(repo, session)
        self.assertEqual((gone.returncode, gone.stdout.strip()), expected)
        marker.write_text("", encoding="utf-8")
        self.assertEqual(json.loads(self.check(repo, session, "--json").stdout)["reason"],
                         "stale: not the latest check")
        # A receipt without a run id is refused even against an empty marker.
        self.receipt(repo, session, run=None)
        marker.write_text("", encoding="utf-8")
        self.assertEqual(self.check(repo, session).returncode, 1)

    def test_edits_need_a_base_that_git_can_name(self):
        repo = self.repo()
        session = f"base-{os.getpid()}"
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        # Nothing edited: nothing to compare, with or without a base.
        self.assertEqual(settings.sign_off_base(repo, set()), "")
        self.assertEqual(settings.sign_off_base(repo, {"a.py"}), settings.git_head(repo))
        # No ref of SIGN_OFF_BASES: cannot say, never "nothing changed".
        subprocess.run(["git", "branch", "-m", "main", "trunk"], cwd=repo, capture_output=True, check=True)
        self.assertIsNone(settings.sign_off_base(repo, {"a.py"}))
        self.assertEqual(settings.sign_off_base(repo, set()), "")
        # main exists but shares no commit with HEAD: git merge-base fails.
        subprocess.run(["git", "branch", "main"], cwd=repo, capture_output=True, check=True)
        subprocess.run(git + ["switch", "-q", "--orphan", "lone"], cwd=repo, capture_output=True, check=True)
        # An orphan branch starts with an empty tree.
        (repo / "a.py").write_text("a = 1\n")
        for args in (["add", "a.py"], ["commit", "-qm", "lone"]):
            subprocess.run(git + args, cwd=repo, capture_output=True, check=True)
        self.assertIsNone(settings.sign_off_base(repo, {"a.py"}))
        self.edits(session, "a.py")
        self.assertIsNone(settings.sign_off_inputs(repo, session)[0]["base"])

    def test_the_factory_base_is_resolved_without_logged_edits(self):
        # AEI-19: shell edits reach no edit hook, so the receipt's base never depends on the edited-files log.
        repo = self.repo()
        session = f"shell-base-{os.getpid()}"
        inputs, edited = settings.sign_off_inputs(repo, session)
        self.assertEqual(edited, set())
        self.assertEqual(inputs["base"], settings.git_head(repo))
        self.assertEqual(settings.resolve_base(repo), settings.git_head(repo))
        # No base ref: cannot say, never an empty base that a pass could be bound to.
        subprocess.run(["git", "branch", "-m", "main", "trunk"], cwd=repo, capture_output=True, check=True)
        self.assertIsNone(settings.sign_off_inputs(repo, session)[0]["base"])

    def test_an_unbound_session_key_names_no_receipt(self):
        # The per-clone key tools/agents/hook.py falls back to without a native id or nonce is shared by sessions.
        for unbound in ("devin-local-0123456789abcdef", "droid-local-0123456789abcdef",
                        "antigravity-local-0123456789abcdef"):
            self.assertTrue(settings.unbound_session(unbound), unbound)
            self.assertIsNone(settings.sign_off_report(unbound), unbound)
        for bound in ("devin-session-" + "a" * 40, "devin-" + "a" * 40, "codex-local-0123456789abcdef",
                      "devin-local-0123", "s1", None):
            self.assertFalse(settings.unbound_session(bound), bound)
        repo = self.repo()
        unbound = "devin-local-0123456789abcdef"
        # Even a passing receipt planted under the key, with its run marker, is refused.
        path = repo / settings.SIGN_OFF_REPORTS / f"{unbound}.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"session": unbound, "status": "pass", "run": "r",
                                    **settings.sign_off_inputs(repo, unbound)[0]}), encoding="utf-8")
        marker = settings.sign_off_run(unbound)
        self.addCleanup(marker.unlink, missing_ok=True)
        marker.write_text("r\n", encoding="utf-8")
        self.assertEqual(settings.sign_off_check(repo, unbound), (1, "unbound session"))
        result = self.check(repo, unbound)
        self.assertEqual((result.returncode, result.stdout.strip()),
                         (1, "sign-off: not current: unbound session (no receipt)"))

    def test_the_on_demand_run_is_refused_outside_the_factory_profile(self):
        repo = self.repo()
        result = subprocess.run([sys.executable, str(CLI), "--root", str(repo), "sign-off", "s1", "--run"],
                                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertEqual(result.stderr.strip(),
                         "sign-off: --run is for the factory profile only; nothing was checked or written")
        self.assertFalse((repo / ".aeion").exists())

    def test_sign_off_check_refuses_every_other_receipt(self):
        repo = self.repo()
        self.receipt(repo, "s1", status="needs_fix")
        self.receipt(repo, "s2", session="s3")
        self.receipt(repo, "s4", state=None)
        (repo / settings.sign_off_report("s5")).write_text("{", encoding="utf-8")
        for session, reason in (("s1", "needs_fix"), ("s2", "other session"), ("s4", "stale: tree changed"),
                                ("s5", "missing"), ("absent", "missing")):
            result = self.check(repo, session)
            self.assertEqual(result.returncode, 1, session)
            self.assertEqual(result.stdout.strip(),
                             f"sign-off: not current: {reason} ({settings.sign_off_report(session)})")
        # A malformed id is a usage error and reads nothing, not even a passing file it could name.
        (repo / ".aeion/sign-off/a.b.json").write_text(json.dumps({"session": "a.b", "status": "pass"}))
        for bad in ("a.b", "../s1", "a b", "x" * 101):
            result = self.check(repo, bad)
            self.assertEqual((result.returncode, result.stdout), (2, ""), bad)
            self.assertIn("session id", result.stderr)
        self.assertEqual(self.check(repo).returncode, 2)

    def test_factory_sign_off_replaces_temp_marker_symlink_and_checks_staged_only_edits(self):
        repo = self.repo()
        session = f"sec-{os.getpid()}"
        # Copy hooks and doc-links into the temp repo so sign-off.py executes against this repo end-to-end.
        shutil.copytree(ROOT / ".claude/hooks", repo / ".claude/hooks")
        (repo / "tools/knowledge").mkdir(parents=True)
        shutil.copy2(ROOT / "tools/knowledge/doc-links", repo / "tools/knowledge/doc-links")
        (repo / "knowledge/components").mkdir(parents=True)
        (repo / "knowledge/components/app.md").write_text(
            "---\ntype: Component\ntitle: App\ndescription: App spec.\nstatus: stable\nscope: app\n"
            "generated:\n  by: test\n  at: 2026-01-01T00:00:00Z\nsources:\n  - resource: ../../a.py\n---\n# App\n"
        )
        (repo / "a.py").write_text("# Spec: knowledge/components/app.md\na = 1\n")
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        for args in (["add", "."], ["commit", "-qm", "cover a.py"]):
            subprocess.run(git + args, cwd=repo, capture_output=True, check=True)
        (repo / ".aeion").mkdir(exist_ok=True)
        (repo / ".aeion/settings.json").write_text(json.dumps({"profile": "factory"}), encoding="utf-8")
        # 1. Pre-plant a symlink at sign_off_run(session) pointing to a sensitive victim file.
        victim = self.root / "victim.txt"
        victim.write_text("UNTOUCHED\n", encoding="utf-8")
        marker = settings.sign_off_run(session)
        marker.unlink(missing_ok=True)
        marker.symlink_to(victim)
        self.addCleanup(marker.unlink, missing_ok=True)
        # 2. Stage a code change to a.py without updating its doc, then revert working copy to HEAD.
        (repo / "a.py").write_text("# Spec: knowledge/components/app.md\na = 2\n")
        subprocess.run(["git", "add", "a.py"], cwd=repo, capture_output=True, check=True)
        (repo / "a.py").write_text("# Spec: knowledge/components/app.md\na = 1\n")
        self.edits(session, "a.py")
        # Run sign-off on demand via CLI (which invokes repo/.claude/hooks/sign-off.py)
        run = subprocess.run([sys.executable, str(CLI), "--root", str(repo), "sign-off", session, "--run"],
                             capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
        # Victim file must remain completely untouched, and marker must no longer be a symlink!
        self.assertEqual(victim.read_text(encoding="utf-8"), "UNTOUCHED\n")
        self.assertFalse(marker.is_symlink())
        # Staged-only edit without doc update must fail sign-off (needs_fix, exit 1), NEVER pass! With something staged
        # doc-links --worktree compares the index a commit would take, which holds the changed a.py (AEI-22); that
        # index also differs from the checked working tree, which is the partly staged finding.
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("RULE L3 a.py changed", run.stdout)
        self.assertIn("a.py is partly staged", run.stdout)
        # 3. Replacing marker with a symlink after run must also fail closed in sign_off_check.
        self.receipt(repo, session, status="pass")
        real_run = marker.read_text(encoding="utf-8")
        target_run = self.root / "run-target.txt"
        target_run.write_text(real_run, encoding="utf-8")
        marker.unlink()
        marker.symlink_to(target_run)
        self.assertEqual(settings.sign_off_check(repo, session)[0], 1)

    def test_profile_abbreviations_are_refused_and_stale_handover_invalidates_receipt(self):
        repo = self.repo()
        # 1. argparse allow_abbrev=False refuses abbreviated --pr / --prof flags on aeion-settings.
        for abbr in ("--pr", "--prof", "--pr=human"):
            res = subprocess.run([sys.executable, str(CLI), "--root", str(repo), abbr, *([] if "=" in abbr else ["human"])],
                                 capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
            self.assertEqual(res.returncode, 2, abbr)
            self.assertFalse((repo / ".aeion/settings.json").exists(), abbr)
        # guard-bash.py also blocks abbreviated --profile prefixes directly (exit 2 + reason on stderr).
        for cmd in ("tools/aeion-settings --pr human", "tools/aeion-settings --prof=human"):
            out = subprocess.run([sys.executable, str(ROOT / ".claude/hooks/guard-bash.py")],
                                 input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}}),
                                 capture_output=True, text=True, timeout=30)
            self.assertEqual(out.returncode, 2, cmd)
            self.assertIn("owner's settings", out.stderr, cmd)
        # 2. A handover becoming behind (git-ignored work/handovers/<session>.md) invalidates a pass receipt.
        session = f"ho-{os.getpid()}"
        (repo / ".gitignore").write_text("build/\nwork/handovers/\n")
        (repo / "work/handovers").mkdir(parents=True)
        ho = repo / f"work/handovers/{session}.md"
        ho.write_text(f"# Handover {session}\n\n## Scope\nReal progress.\n", encoding="utf-8")
        self.receipt(repo, session, status="pass")
        self.assertEqual(self.check(repo, session).returncode, 0)
        # Make the handover older than HEAD so handovers.behind() reports ["HEAD"].
        os.utime(ho, (946684800, 946684800))
        stale = self.check(repo, session, "--json")
        self.assertEqual(stale.returncode, 1)
        self.assertEqual(json.loads(stale.stdout)["reason"], "stale: handover changed")


if __name__ == "__main__":
    unittest.main()
