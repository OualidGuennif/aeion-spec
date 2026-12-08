# Security policy

Security fixes go to the default branch; older releases are not maintained unless stated here.

## Reporting a vulnerability

Report it privately to the maintainers (a private advisory on the forge, or the private channel
named here: `<fill in>`). Never put exploit details, credentials, personal data or raw production
logs in an issue, a pull request or a commit. If a credential may have leaked, say so at once
without copying it: it is rotated, not just deleted.

## Where the rules are

- [Security policy](knowledge/policies/security.md): secrets, untrusted input, access boundaries,
  scans and reviews.
- [Engineering policy](knowledge/policies/engineering.md): how changes are made and reviewed.


## Supply Chain Security & 14-Day Quarantine Policy

To defend against cascading supply-chain compromises across PyPI, npm, Docker Hub, and GitHub Actions:

1. **Mandatory 14-Day Quarantine (Cooldown)**:
   - Every new dependency version, container image digest, or GitHub Action update must age at least **14 days** after publication before adoption.
   - Enforced automatically via `.github/renovate.json` (`minimumReleaseAge: "14 days"`, `internalChecksFilter: "strict"`).
2. **Strict Pinning & Frozen Lockfiles**:
   - CI and container builds must use frozen lockfiles (`--frozen-lockfile`, `--frozen`, `npm ci --ignore-scripts`, or `pip install --require-hashes`) and immutable digests (40-char commit SHAs for GitHub Actions, `@sha256:` digests for Docker base images).
   - Never run floating `pip install <pkg>` or `npm install <pkg>` in CI or Dockerfiles.
3. **Adding or Updating a Dependency**:
   - Prefer Renovate PRs after the 14-day window.
   - For manual additions, verify package age (≥ 14 days), update the lockfile with hashes, and confirm CI passes before merge.
4. **Critical CVE Fast-Lane Exception**:
   - The 14-day quarantine may be bypassed **only** for a verified critical security vulnerability (CVE / GHSA / CISA KEV matching our SBOM).
   - Document the exact CVE/GHSA ID in the PR description, apply a targeted version pin (or Renovate `cve-fast-lane` PR), and require explicit owner approval before merge.
