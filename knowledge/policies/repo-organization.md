---
type: Policy
title: "Repository organization"
description: "A layout decided before the first feature, folders by role, one dependency direction, and what keeps the repository readable by a person as it grows."
status: stable
generated:
  by: aeion-template/1.0
  at: 2026-11-30T00:00:00Z
sources:
  - resource: ../../AGENTS.md
    title: "The one repository map"
  - resource: ../../tools/repo-health/repo-health
    title: "The folder cap it enforces and the growth warnings it prints"
---

# Repository organization

A person who opens the repository finds where a thing lives without asking. A project lists its
code roots in this doc's `sources`, so the [doc gate](../components/doc-gate.md) asks for this page
before an edit under them.

## Top level

- **At most seven to nine top-level folders, named by role** (`apps/` or `services/`, `packages/`
  or `libs/`, `infra/`, `knowledge/`, `tools/`, `work/`); never after a version (`v2/`, `new/`).
- **One home per concern:** one repository map (in `AGENTS.md`), one place for runbooks, one for
  scripts, one copy of each rule. The `README.md` is for humans, about forty lines.
- **Nothing generated is tracked:** build outputs, caches, compiled files, editor metadata.
- **English names, by what a thing does.**

## Decided before the first feature

The layout is part of the first plan, and the owner says yes to it. Code never starts in one
folder "for now": the second feature copies whatever the first one did.

- Applications live in `apps/<name>`; code that two of them use lives in `packages/<name>`. A
  project with one application may keep it at the root in `src/`, split the same way.
- Inside an application, folders by role, named for what they hold: the routes or screens, the
  components, the server code, the logic that neither draws nor stores, the public files.
- Server code and client code never share a folder: what runs in a browser is public, and a
  secret beside it leaks.
- Tests sit beside the file they test, or in one `tests/` folder per application; one way per project.

| Project | A layout that works |
| --- | --- |
| A web application with its API | `apps/web/src/` with `app/` (routes), `components/`, `lib/`, `server/`; `apps/web/public/` |
| A command-line tool or a library | `src/<name>/` by role (`cli`, `core`, `io`); `tests/` |
| Several applications | `apps/<name>/` each as above; `packages/<name>/` for what two of them use |

## One dependency direction

- An application depends on packages; a package never imports from an application.
- A screen calls logic, and logic calls data access. Nothing reaches back up, and a screen never
  queries the database itself.
- A decision (a state, a permission, a price) is a pure function with its test beside it; the code
  around it only fetches and stores.
- Shared code moves to a package when a second real user appears, not before
  ([engineering](engineering.md)).

## As the project grows

- A folder with more than about 25 source files is split by feature, and a file over about 600
  lines along a real seam. `tools/repo-health/repo-health` warns at both, at every session start,
  and fails only past 1,500 lines.
- Each `apps/<name>` and `packages/<name>` has a short `README.md`: what it is, how to run and
  test it. `repo-health` warns when one is missing.
- A new top-level folder adds its line to the map in `AGENTS.md` in the same change.
- **A move is one pull request** that updates every reference: build files, container contexts,
  CI, deploy scripts, docs, hooks, skills, and absolute paths on servers. A runtime path ships
  with a deploy.
- **Delete before you add:** stale reports, duplicated maps, dead pointers.
