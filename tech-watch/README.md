# Technical watch

A repeatable method to find what is worth changing in this repository, from current evidence and
primary sources, and to hand it over as one small, dated package. Run it with the skill
`tech-watch`, or on a schedule (`loops/orchestrator.sh watch`, monthly by default).

## 1. Start from current evidence

- Read `AGENTS.md`, `knowledge/index.md`, the concepts the topic touches, and `work/current.md`.
- Record the branch, whether the working tree is clean, the commit you inspected, and a cutoff date.
- Inspect the real code: callers, contracts, tests, configuration, the versions actually pinned
  (lockfiles, images, the CI matrix). State what you could not inspect.
- Include the aeion-framework service: the range framework mode accepts and the release it was
  tested on are `SUPPORTED` and `TESTED` in `.claude/hooks/aeion_settings.py`. A new framework release
  is checked against its OpenAPI and bumped there, with `tools/framework/tests/` updated to its shapes.

## 2. Form findings before reading older reports

Look at `pending/*/index.md` only to avoid duplicating an open item: reuse the item that already
covers an issue. Never copy an older finding, test result or production state into a new package.

## 3. Search and judge

- **Sources, newest first:** official docs, release notes and security advisories **for the
  versions this project pins**; papers and preprints; credible practitioners. Open the original
  behind every post or summary. The watch loop fetches only the domains listed in
  [`fetch-domains.txt`](fetch-domains.txt); add your pinned dependencies' documentation domains
  there, never a domain where anyone can publish a page.
- **Record** for each source: the query, the retrieval date, its publication or version date, its
  kind (documented capability, reported benchmark, locally observed result, unresolved hypothesis)
  and how deeply you read it.
- **Check the claim:** method, comparator, measurement, horizon, leakage, costs, limitations.
- **Search the repository first:** does it already do this, or something close?
- **Decide, for each idea:** *adopt*, *evaluate*, *retain* (keep what we have), *defer* or *reject*,
  with its local fit and the smallest useful experiment. No quota: "nothing worth changing" is a
  valid result. No new dependency, service or platform without a demonstrated need.
- Production checks, if any, are bounded and read-only. A watch never authorizes a deploy, a
  restart, a policy change, a paid experiment or a message on someone's behalf.

## 4. Deliver one package

- Create `pending/YYYY-MM-DD-<topic>/index.md` (add a suffix if the name exists; never overwrite).
- The index holds: the baseline commit and cutoff; the scope; a table **ID · Priority · State
  (OPEN, BLOCKED, NEEDS_OWNER) · Smallest next action and acceptance · Detail · Resolution
  evidence**; designs kept unchanged; rejected alternatives (listed, not turned into tasks).
- Tasks already in `work/current.md` are pointed to, never duplicated.
- Each recommendation separates observation, confirmed cause, hypothesis and proposed fix.
- Supporting files stay in the package; every link resolves; nothing outside the package names it.
- Open one pull request with the package. The watch loop writes the package and its description
  (`.aeion/loop-bodies/watch-pr.md`) only; the orchestrator commits, pushes and opens the pull
  request, and publishes nothing when a file outside `tech-watch/pending/` changed.

## 5. Process and close a package

1. Re-check the item's evidence in the current checkout; make one coherent, minimal change; run
   the checks.
2. Record a terminal disposition with its evidence in the package index: **IMPLEMENTED**,
   **ALREADY_FIXED**, **NOT_APPLICABLE**, **DECLINED** (an owner decision) or **TRACKED_ELSEWHERE**
   (a real, existing task). OPEN, BLOCKED and NEEDS_OWNER are not finished.
3. Move durable facts into `knowledge/`; update an existing `work/current.md` entry rather than
   adding one.
4. When every item is terminal, delete the whole package folder in the closing commit. Git is the
   archive; there is no `done/` folder.

## Standing topics

Every watch covers these, whatever else it looks at.

- **Cryptography.** Follow SHA-2, RSA, the elliptic curves (Ed25519, P-256) and post-quantum
  (ML-KEM, FIPS 203; ML-DSA, FIPS 204) against the choices in
  [the crypto policy](../knowledge/policies/crypto.md). Read primary sources only: IACR ePrint
  (`eprint.iacr.org`), NIST CSRC (FIPS, SP 800-131A transitions) and ANSSI (`cyber.gouv.fr`).
  Adopt a change only on an attack against the full algorithm or an official recommendation
  (NIST, ANSSI, IETF/CFRG); a reduced-step result, a blog post or a vendor note without its primary
  source is recorded as *retain*. An adopted change is one package that names the algorithm, the
  stored values that carry its label and the migration steps of that policy.
