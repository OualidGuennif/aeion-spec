---
name: spec
description: Writes or updates the eight sections of a component doc, the spec, before its code changes - intent, data sources, inputs, outputs and refusals, invariants with their tests, determinism, acceptance checks, out of scope - plus a ninth, Interface, for a component with screens. Use when a feature is added or a component's behaviour changes.
---

# Spec

## Overview
The spec is the source of truth; the code implements it. Format: `knowledge/policies/specs-first.md`.

## When to use
A new feature, a changed contract, a new refusal or error. Not for a refactor that keeps behaviour.

## Process
1. Find the component doc (`knowledge/components/`), or start one from `_template.md`. Write Intent
   and Outputs first (every refusal and error code), then Inputs, Invariants (each naming its test;
   high or critical risk: a normal and a refusal case, one integration), Determinism, Acceptance
   checks (commands), Out of scope. A component with screens also gets `## Interface` before any
   screen is built: the screens, how each is reached and left on a phone and on a desktop, the
   empty, loading and error states, the shared blocks reused, the pages and guides read
   (`knowledge/policies/ui-ux.md`). List its interface folder in that policy's `sources`, so the
   doc gate asks for the policy before an edit there.
2. A choice you may not make goes to `knowledge/decisions/` as an open question for the owner.
   Never invent the answer. Framework mode on: the requirements are the service's; the doc explains
   how the code meets them and names their IDs, and a disagreement goes to `axiom-proposals.md` (skill `framework`).
3. Add the code files to `sources`, and a `Spec: knowledge/components/<doc>.md` line to each file.
4. Write the acceptance checks as tests that fail today.
5. `tools/knowledge/knowledge-check` and `tools/knowledge/doc-links`.

## Rationalizations
| Excuse | Rebuttal |
| --- | --- |
| "The code is the spec" | The code says what it does, not what it must do or refuse. |

## Red flags
An invariant with no test; an output section without its errors.

## Verification
- [ ] Every open choice is a decision record waiting for the owner, not an invented answer.
- [ ] The eight sections exist; each invariant names a test.
- [ ] A component with screens has `## Interface`, and the owner saw it before the code.
- [ ] The new acceptance tests fail before the change.

## Specify observable failure behavior
For a changed boundary, state who may call it, accepted data, stable outputs/errors and
side effects. Identify compatibility for existing callers and stored records. For retries
or concurrent writers, name identity/deduplication, transaction/ordering assumptions and
recovery after partial failure; do not claim exactly-once delivery without a guarantee.

Map each acceptance case to an observable result and an actual owning test/command. Where
behavior is already specified, amend that contract instead of creating a parallel document.
For documentation-only work use relevant structure/link checks, not contrived failing code tests.
