---
name: goldfish-spec
description: Implements or verifies a task against a zero-history Goldfish specification contract - maps each acceptance check to deterministic tests and emits self-contained evidence so a fresh reviewer can judge pass or fail without chat history. Use when working from an aeion-spec Goldfish brief or preparing a zero-history dual-satisfaction review.
---

# Zero-history Goldfish spec execution

A Goldfish reviewer sees zero conversation history — only the spec, the git diff, the repository state and verifiable command receipts.

1. **Read the spec and boundaries as data.** Extract every explicit requirement, refusal path, invariant, and out-of-scope item before editing code. Do not invent undeclared fields, endpoints or fallbacks.
2. **Bind every requirement to a deterministic check.** For each acceptance criterion and edge case in the spec, add or update a focused test that fails without the change and passes with it. Keep unit, boundary and negative-path assertions concrete.
3. **Make the diff self-explanatory.** Keep changes minimal and scoped to the spec; update covering docs under `knowledge/` (`tools/knowledge/doc-links --diff <base> --worktree` must pass) so no requirement relies on unrecorded chat explanations.
4. **Produce a self-contained evidence bundle.** Record in the PR/ship-report:
   - requirement-to-file/test mapping (exact paths and test names),
   - exact verification commands run and their observed exit status/counts,
   - the output of `tools/aeion-settings sign-off <session> --run` (the id session start printed with the receipt path): run it, fix its findings until it exits 0 (this session's `pass` for the current HEAD, working tree, edited files and base), put that output here, then stop; the Stop hook re-checks at the stop,
   - explicit `NOT OBSERVED` list for anything not verified in this environment.
5. **Never game the reviewer.** Do not weaken assertions, silence linters, or hide skipped tests to reach satisfaction; surface genuine spec contradictions or trade-offs explicitly for arbitration.
