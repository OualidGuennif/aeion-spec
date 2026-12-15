#!/usr/bin/env python3
"""Fixture tests for tools/security/crypto-check: throwaway git repos, the real tool run with --root.

Each sample line below names an algorithm on purpose, so it carries the check's own waiver.
Run with: python3 tools/security/tests/test_crypto_check.py
"""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "crypto-check"
GIT = ("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid")
ADR = """---
type: Decision
title: "ADR-003 keep {algorithm}"
description: "A partner verifies nothing else."
status: stable
sources:
  - resource: ../../{source}
    title: "The verifier"
---

# ADR-003 - keep {algorithm} for the partner's tokens
"""


class CryptoCheck(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.repo, True)
        (self.repo / "knowledge/decisions").mkdir(parents=True)
        self.write("src/app.py", "import hashlib\n")
        self.git("init", "-q", "-b", "main")
        self.commit("base")
        self.git("checkout", "-q", "-b", "work")

    def git(self, *args):
        return subprocess.run([*GIT, *args], cwd=self.repo, capture_output=True, text=True, check=True)

    def write(self, path, text):
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def commit(self, message="change"):
        self.git("add", "-A")
        self.git("commit", "-qm", message)

    def check(self, *extra):
        return subprocess.run(["python3", str(TOOL), "--root", str(self.repo), "--diff", "main", *extra],
                              capture_output=True, text=True)

    def added(self, path, *lines):
        self.write(path, "".join(line + "\n" for line in lines))
        self.commit()
        return self.check()

    def test_forbidden_algorithms_fail_with_their_line(self):
        result = self.added("src/app.py", "import hashlib", "digest = hashlib.md5(data)")  # crypto-check: test sample
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("RULE C1 src/app.py:2: MD5 is forbidden", result.stdout)  # crypto-check: test sample
        for line in ('Mac.getInstance("HmacSHA1")', 'Signature.getInstance("SHA1withRSA")',  # crypto-check: test sample
                     'hash = "sha-1"', "SecretKeyFactory.getInstance(\"PBKDF2WithHmacSHA1\")",  # crypto-check: test sample
                     'jwt.decode(token, key, algorithms=["none"])', '{"alg": "none"}', "alg: none",  # crypto-check: test sample
                     "JWT.require(Algorithm.none())",  # crypto-check: test sample
                     # One allowed `none` anywhere in an allowlist admits an unsigned token.
                     'jwt.decode(token, key, algorithms=["ES256", "none"])',  # crypto-check: test sample
                     "jwt.verify(token, key, { algorithms: ['EdDSA', 'None'] })",  # crypto-check: test sample
                     'jwt.decode(t, k, algorithms=("ES256", "none"))', 'algorithms={"ES256", "none"}',  # crypto-check: test sample
                     'jwt.WithValidMethods([]string{"ES256", "none"})', 'ALLOWED_ALGS = ["EdDSA", "none"]',  # crypto-check: test sample
                     "allowedAlgorithms: ['none']", "algorithm: none", "algorithms: [ES256, none]",  # crypto-check: test sample
                     "JWSAlgorithm.NONE", "token.Method == jwt.SigningMethodNone",  # crypto-check: test sample
                     'header["alg"] = "none"', "$header['alg'] = 'none';",  # crypto-check: test sample
                     'validMethods := []string{"ES256", "none"}',  # crypto-check: test sample
                     "$header = ['alg' => 'none'];", "array('alg' => 'none')", '{ "alg" => "none" }'):  # crypto-check: test sample
            with self.subTest(line=line):
                self.assertIn("RULE C1", self.added("src/app.py", line).stdout)

    def test_strong_algorithms_and_python_none_pass(self):
        for line in ("hashlib.sha256(token).hexdigest()", "hashlib.sha512(data)", 'jwt.encode(c, k, algorithm="ES256")',
                     'jwt.encode(c, k, algorithm="EdDSA")', "def sign(data, algorithm=None):", "argon2.hash(password)",
                     'jwt.decode(token, key, algorithms=["ES256", "EdDSA"])', 'status = "none"',
                     'payload = {"algorithm": None}', "def verify(token, algorithm: Optional[str] = None):",
                     'legal = "none"', "display: none",
                     'if header["alg"] == "none": raise InvalidToken()', "if (alg !== 'none') { accept(); }",
                     # RSA encryption is outside the policy's table; only its signatures are compatibility-only.
                     "crypto.publicEncrypt({ key, padding: crypto.constants.RSA_PKCS1_OAEP_PADDING }, data)"):
            with self.subTest(line=line):
                result = self.added("src/app.py", line)
                self.assertEqual(result.returncode, 0, result.stdout)

    def test_a_declared_non_security_use_passes(self):
        result = self.added("src/cache.py", "key = hashlib.md5(path).hexdigest()  # crypto-check: cache key, not security")  # crypto-check: test sample
        self.assertEqual(result.returncode, 0, result.stdout)
        # A waiver without its reason is no waiver.
        result = self.added("src/cache.py", "key = hashlib.md5(path).hexdigest()  # crypto-check:")  # crypto-check: test sample
        self.assertEqual(result.returncode, 1, result.stdout)

    def test_docs_lockfiles_and_existing_lines_are_not_read(self):
        self.write("docs/notes.md", "Never MD5 or SHA-1.\n")  # crypto-check: test sample
        self.write("package-lock.json", '"integrity": "sha1-abc"\n')  # crypto-check: test sample
        self.commit()
        self.assertEqual(self.check().returncode, 0)
        # A line already on the base branch is not the change's: only what it adds is judged.
        self.git("checkout", "-q", "main")
        self.write("src/legacy.py", "h = hashlib.md5(x)\n")  # crypto-check: test sample
        self.commit("legacy")
        self.git("checkout", "-q", "-b", "later")
        self.write("src/legacy.py", "h = hashlib.md5(x)\nprint(h)\n")  # crypto-check: test sample
        self.commit()
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_an_added_line_that_looks_like_a_header_is_still_read(self):
        result = self.added("src/app.py", "import hashlib", "++ x = hashlib.md5(y)")  # crypto-check: test sample
        self.assertIn("RULE C1 src/app.py:2", result.stdout)

    def test_paths_with_spaces_or_quotes_keep_their_name(self):
        # Git ends a `+++` path holding a space with a tab, and quotes one holding a quote or a backslash.
        self.write("docs/my notes.md", "Never MD5.\n")  # crypto-check: test sample
        self.write("my dir/package-lock.json", '"integrity": "sha1-abc"\n')  # crypto-check: test sample
        self.commit()
        self.assertEqual(self.check().returncode, 0, self.check().stdout)
        self.write("knowledge/decisions/ADR-003-partner.md", ADR.format(algorithm="RS256", source="src/my auth.py"))  # crypto-check: test sample
        result = self.added("src/my auth.py", 'jwt.encode(claims, key, algorithm="RS256")')  # crypto-check: test sample
        self.assertEqual(result.returncode, 0, result.stdout)
        for path in ("src/my app.py", 'src/we"ird.py', "src/back\\slash.py"):
            with self.subTest(path=path):
                result = self.added(path, "d = hashlib.md5(x)")  # crypto-check: test sample
                self.assertIn(f"RULE C1 {path}:1: MD5", result.stdout)  # crypto-check: test sample

    def test_a_carriage_return_or_form_feed_inside_a_line_hides_nothing(self):
        for mark in ("\r", "\f", "\v", "\u2028"):
            with self.subTest(mark=repr(mark)):
                result = self.added("src/app.py", "import hashlib", f"x = 1{mark}d = hashlib.md5(y)")  # crypto-check: test sample
                self.assertIn("RULE C1 src/app.py:2", result.stdout)

    def test_compatibility_algorithms_need_an_adr_naming_file_and_algorithm(self):
        result = self.added("src/auth.py", 'jwt.encode(claims, key, algorithm="RS256")')  # crypto-check: test sample
        self.assertEqual(result.returncode, 1)
        self.assertIn("RULE C2 src/auth.py:1: RS256 is for compatibility only", result.stdout)  # crypto-check: test sample
        for line in ("bcrypt.hashpw(pw, salt)", "crypto.scryptSync(pw, salt, 64)", "padding.PKCS1v15()",  # crypto-check: test sample
                     "jwt.NewWithClaims(jwt.SigningMethodRS256, claims)", "jwt.SigningMethodPS512",  # crypto-check: test sample
                     "Algorithm.RSA256(publicKey, privateKey)",  # crypto-check: test sample
                     'subtle.sign({ name: "RSA-PSS", saltLength: 32 }, key, data)',  # crypto-check: test sample
                     "private_key.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256())), hashes.SHA256())",  # crypto-check: test sample
                     "sig, err := rsa.SignPSS(rand.Reader, key, crypto.SHA256, digest, nil)",  # crypto-check: test sample
                     "err := rsa.VerifyPSS(pub, crypto.SHA256, digest, sig, nil)",  # crypto-check: test sample
                     'Signature.getInstance("RSASSA-PSS")',  # crypto-check: test sample
                     "crypto.sign('sha256', data, { key, padding: crypto.constants.RSA_PKCS1_PSS_PADDING })",  # crypto-check: test sample
                     "{ key, padding: crypto.constants.RSA_PKCS1_PADDING }",  # crypto-check: test sample
                     "hashlib.pbkdf2_hmac('sha256', pw, salt, 600000)"):  # crypto-check: test sample
            with self.subTest(line=line):
                self.assertIn("RULE C2", self.added("src/auth.py", line).stdout)
        # An ADR that lists the file but names another algorithm covers nothing here.
        self.write("knowledge/decisions/ADR-003-partner.md", ADR.format(algorithm="bcrypt", source="src/auth.py"))  # crypto-check: test sample
        self.assertEqual(self.added("src/auth.py", 'jwt.encode(claims, key, algorithm="RS256")').returncode, 1)  # crypto-check: test sample
        # Listing the file (or a folder holding it) and naming the algorithm records the exception.
        for source in ("src/auth.py", "src"):
            with self.subTest(source=source):
                self.write("knowledge/decisions/ADR-003-partner.md", ADR.format(algorithm="RS256", source=source))  # crypto-check: test sample
                result = self.added("src/auth.py", 'jwt.encode(claims, key, algorithm="RS256")')  # crypto-check: test sample
                self.assertEqual(result.returncode, 0, result.stdout)
        # Each algorithm on a line needs its own ADR: naming one RSA signature covers no other beside it.
        result = self.added("src/auth.py", 'jwt.decode(t, k, algorithms=["RS256", "PS256"])')  # crypto-check: test sample
        self.assertNotIn("RS256 is for", result.stdout)  # crypto-check: test sample
        self.assertIn("RULE C2 src/auth.py:1: PS256 is for compatibility only", result.stdout)  # crypto-check: test sample
        # The ADR covers the file it lists and nothing else.
        self.write("knowledge/decisions/ADR-003-partner.md", ADR.format(algorithm="RS256", source="src/auth.py"))  # crypto-check: test sample
        result = self.added("lib/verify.py", "verify(token, alg='RS256')")  # crypto-check: test sample
        self.assertIn("RULE C2 lib/verify.py:1", result.stdout)

    def test_worktree_never_follows_an_untracked_link(self):
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside, True)
        (outside / "secret.py").write_text("h = hashlib.md5(x)\n")  # crypto-check: test sample
        (self.repo / "src/link.py").symlink_to(outside / "secret.py")
        result = self.check("--worktree")
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_worktree_adds_uncommitted_and_untracked_lines(self):
        (self.repo / "src/app.py").write_text("import hashlib\nh = hashlib.md5(x)\n")  # crypto-check: test sample
        self.write("src/new.py", "s = hashlib.sha1(x)\n")  # crypto-check: test sample
        self.assertEqual(self.check().returncode, 0)
        result = self.check("--worktree")
        self.assertIn("RULE C1 src/app.py:2", result.stdout)
        self.assertIn("RULE C1 src/new.py:1", result.stdout)


if __name__ == "__main__":
    unittest.main()
