---
type: Policy
title: "Cryptography"
description: "Which hash, signature and key to use for each job, the label that lets an algorithm change, what moves a choice, and the check on a change."
status: stable
review_after: 2027-06-08
generated:
  by: aeion-template/4.4
  at: 2026-12-08
verified:
  - at: 2026-12-08
    what: "test_crypto_check.py: 10 passed; its cases for none in any allowlist shape, Go and java-jwt RSA names, a CR in a line, paths with spaces and an untracked link fail on earlier versions; a scratch MD5 and RS256 commit failed C1 and C2, then passed with a waiver and an ADR"
sources:
  - resource: ../../tools/security/crypto-check
    title: "The check on the lines a change adds"
  - resource: ../../tools/security/tests/test_crypto_check.py
    title: "Its tests"
  - resource: ../../.claude/skills/security-scan/SKILL.md
    title: "security-scan, which runs it"
  - resource: ../../tech-watch/README.md
    title: "The standing cryptography watch"
  - resource: owner-message:2026-12-08
    title: "An adopted project doubted SHA-256 after 2026 articles on reduced-step attacks"
  - resource: https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html
    title: "OWASP: argon2id, at least 19 MiB, 2 iterations, 1 degree of parallelism"
  - resource: https://www.rfc-editor.org/rfc/rfc9106
    title: "RFC 9106: Argon2"
  - resource: https://www.rfc-editor.org/rfc/rfc8725
    title: "RFC 8725: JWT best current practices (pin the algorithm, never alg none)"
  - resource: https://www.rfc-editor.org/rfc/rfc7518
    title: "RFC 7518: JWA, the alg names"
  - resource: https://www.rfc-editor.org/rfc/rfc8037
    title: "RFC 8037: EdDSA (Ed25519) in JOSE"
  - resource: https://csrc.nist.gov/pubs/fips/180-4/upd1/final
    title: "NIST FIPS 180-4: the SHA-2 family"
  - resource: https://csrc.nist.gov/pubs/fips/186-5/final
    title: "NIST FIPS 186-5: digital signatures, EdDSA included"
  - resource: https://csrc.nist.gov/pubs/sp/800/131/a/r2/final
    title: "NIST SP 800-131A Rev. 2: algorithm transitions (SHA-1 disallowed for signatures)"
  - resource: https://csrc.nist.gov/pubs/fips/203/final
    title: "NIST FIPS 203: ML-KEM"
  - resource: https://csrc.nist.gov/pubs/fips/204/final
    title: "NIST FIPS 204: ML-DSA"
  - resource: https://cyber.gouv.fr/publications/mecanismes-cryptographiques
    title: "ANSSI: cryptographic mechanisms, rules and recommendations"
  - resource: https://eprint.iacr.org/
    title: "IACR ePrint: where cryptanalysis is published first"
---

# Cryptography

One choice per job, so a doubt about an algorithm has a rule to settle it; a label on every stored
value, so changing an algorithm later breaks nothing; and one rule for what may move a choice.

## What to use

| Job | Use | Compatibility only, with an ADR | Never |
| --- | --- | --- | --- |
| Passwords | argon2id, at least 19 MiB, 2 iterations, 1 lane (OWASP), stored as its PHC string | bcrypt, scrypt, PBKDF2: verify an existing hash, then rehash it to argon2id at that login | MD5, SHA-1, any fast hash, encryption |
| Random tokens (sessions, resets, API keys) | 128 bits or more from the OS CSPRNG; store `sha256:<hex>` of the token, or HMAC-SHA-256 under a server key; compare in constant time | | the token itself; a fast hash of a password or any guessable value |
| Signatures | Ed25519 (EdDSA) or ES256 (ECDSA P-256) | RS256 and the other RSA signatures (RS384, RS512, PS256-PS512), for a party that verifies nothing else | `alg: none`; SHA-1 based |
| Message authentication | HMAC-SHA-256, one key per purpose | | MD5, SHA-1 |

The ADR names the party or the stored data that needs the old algorithm, and the way out of it; it
lists the code that uses the algorithm in its `sources` (the check below reads them).

- **The verifier chooses the algorithm, never the token.** Each key verifies an allowlist, ideally
  one algorithm, and any other `alg` is refused (RFC 8725). Otherwise a token signed HS256 with an
  RSA public key as the secret passes as RS256.
- **A shared HMAC key never signs what another party only verifies.** A JWT one service issues
  and another verifies is signed (Ed25519 or ES256): with HS256 the verifier holds the key and can
  mint the issuer's tokens. A payment or webhook provider's HMAC (Adyen, Stripe) is that provider's
  protocol, not a choice: verify it in constant time, with the key in the secret store
  ([security](security.md)).

## Every stored value names its algorithm

| Value | Stored as |
| --- | --- |
| A token digest | `sha256:<hex>` |
| A keyed digest | `hmac-sha256:<key id>:<hex>` |
| A password hash | the PHC string, `$argon2id$v=19$m=19456,t=2,p=1$<salt>$<hash>` |
| A JWT | `alg` and `kid` in its header |

The label picks among the algorithms allowed now; an unknown or retired label is refused, never
guessed. A migration: allow the new algorithm beside the old one; write new values with it; redo
each old value on use (a password at its next login, a signature at its next issue); remove the old
label from the allowlist once a count shows nothing stored uses it. A value that cannot be redone
on use, a token digest, expires instead.

## What moves a choice

Only an attack on the full algorithm or an official recommendation (NIST, ANSSI, IETF/CFRG). The
[watch](../../tech-watch/README.md#standing-topics) follows them. A result on a reduced-step version
measures how far cryptanalysis reaches; it breaks nothing. The 2026 articles that made an adopted
project doubt SHA-256 concerned reduced-step versions, while the 64-step hash holds. A blog post, a
vendor note without its primary source, or a benchmark is recorded and changes nothing.
Post-quantum, ML-KEM (FIPS 203) for key establishment and ML-DSA (FIPS 204) for signatures are the
targets when the watch finds a migration due.

## The check on a change

`tools/security/crypto-check --diff BASE` (`--worktree` adds uncommitted and untracked files) reads
the lines a change adds, so existing code never fails it, and refuses:

- **C1**, a forbidden algorithm: MD5, SHA-1, `alg: none`;
- **C2**, a compatibility-only algorithm (the RSA signatures, PKCS#1 v1.5, bcrypt, scrypt, PBKDF2)
  in a file no ADR in `knowledge/decisions/` covers: the ADR lists the file, or a folder holding it,
  in its `sources` and names the algorithm.

A non-security use, a cache key, git's SHA-1 object id or a checksum against accidental corruption,
carries `crypto-check: <why>` on its line, where a reviewer reads the reason. Markdown is not read,
since docs name algorithms on purpose, and neither are dependency lockfiles, which the package
manager writes; OSV-Scanner in CI covers dependencies. Skill `security-scan` runs the check on the
change under review. It reads one line at a time, so an algorithm list spread over several lines
or built elsewhere is beyond it, and a pattern cannot see a label or who holds an HMAC key: the
skill's manual review asks about those.
