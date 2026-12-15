---
type: Policy
title: "UI and UX"
description: "Sober interfaces: tokens in one file, one centred column, navigation that works on a phone, the sources every UI change reads, and a rendered page as evidence before shipping."
status: stable
generated:
  by: aeion-template/1.0
  at: 2026-11-30T00:00:00Z
sources:
  - resource: https://developer.apple.com/design/human-interface-guidelines/design-principles
    title: "Apple HIG, design principles"
  - resource: https://developer.apple.com/design/human-interface-guidelines/layout
    title: "Apple HIG, layout: align, group with space, backgrounds fill the window"
  - resource: https://developer.apple.com/design/human-interface-guidelines/motion
    title: "Apple HIG, motion: purposeful, brief, optional under Reduce Motion"
  - resource: https://www.w3.org/WAI/WCAG22/Understanding/visual-presentation.html
    title: "WCAG 2.2 SC 1.4.8 Visual Presentation: lines of at most 80 characters"
  - resource: https://github.com/GoogleChrome/modern-web-guidance
    title: "Chrome's Modern Web Guidance: per-pattern guides for agents"
---

# UI and UX

Sober and exact rather than decorative. A project lists its interface folder in this doc's
`sources`, so the [doc gate](../components/doc-gate.md) asks for this page before an edit under it.

## Tokens

- Every colour, radius, font size and spacing value is a token in one file, with a light and a
  dark set (system preference and an explicit choice). A hard-coded colour is a dark-mode bug.
- Text meets WCAG AA (4.5:1). One primary colour and one accent; amber and red only for meaning.
- A spacing scale (for example 4, 8, 12, 16, 20, 28, 44 px) and a type scale; tabular figures for
  amounts and times.

## Page width and grid

- **One centred column.** On a wide window the content stays in one centred column, so the eye
  does not cross a laptop screen from edge to edge. The tokens, with their default values:
  `--page-max` 1140 px for a page, `--page-max-wide` 1240 px for two columns that need it,
  `--page-gutter` `clamp(16px, 4vw, 48px)` for the side margins and `--measure` 68ch for running
  text (WCAG 1.4.8 asks for at most 80 characters). A project changes a value in its token file,
  never per page. A page and its footer share the column's edges; backgrounds still fill the window.
- **One grid.** Blocks that sit side by side share their top, their bottom, their padding and their
  header row, and what follows them reuses their columns. Space separates groups, so text is never
  packed to fill a block.

## Navigation

- Every screen can be reached and left on a phone: a visible way in from the main navigation and
  a visible way back.
- One primary navigation, which shows the current place. On a phone it is a bottom tab bar for up
  to five destinations, otherwise a menu button that opens the full list.
- Nothing exists only on hover: what a hover reveals also opens by tap and by keyboard.
- A screen has its own URL, so reload, back and a shared link land on it. Back returns to the
  previous screen with its state (scroll position, filters, what was typed).
- No horizontal scroll at 375 px. A wide table stacks into cards or scrolls inside its own frame.
- Focus follows the reading order; every control is reachable by keyboard with a visible focus.

## Layout and behaviour

- Phone first: every changed screen checked at 375 px and 1440 px, light and dark. Touch targets
  are at least 44 px.
- Every screen has its empty, loading and error states designed, not left to a default.
- Shared building blocks before new components: page header, section, stat, meter, list, card.
- No inline styles (a strict content security policy will drop them).
- A plain wordmark; no ornament that carries no information; no caption that says nothing.

## Motion

- Motion only to show a change of state (140–220 ms), on `transform` and `opacity` only.
- The markup's own state is the final, complete state: under reduced motion, without JavaScript or
  before hydration the page reads in full and nothing stays hidden.
- None under reduced motion. Nothing flashes more than three times a second; a loop longer than
  five seconds has a pause control.

## Words

- A title names the thing ("Test cards"), never a slogan. A step or a row is one or two short
  sentences of fact; a line that only reassures or sells is cut.
- A deep topic is two or three plain sentences and a link to its documentation, not a restatement.

## Sources every UI change follows

The owner should not have to ask for these, in any project:

- **Apple HIG.** Read the page that matches the change (design principles, layout, typography,
  motion, accessibility) before designing it. On the web it is the reference for clarity,
  hierarchy and spacing, not a reason to imitate a platform's controls.
- **Chrome's Modern Web Guidance.** Read the guides that match, from the repository:
  `gh api repos/GoogleChrome/modern-web-guidance/contents/skills/modern-web-guidance/guides/css/css.md -H "Accept: application/vnd.github.raw"`.
  Always `accessibility/accessibility` and `css/css`, then the pattern's own guide (a dialog, a
  table, a form, motion); `skills/modern-web-guidance/SKILL.md` there says how they are named. Its
  `npx modern-web-guidance` command is not run: it executes an unpinned package, and an install
  waits for the owner's yes ([owner preferences](owner-preferences.md)). A Baseline Widely
  available feature needs no fallback; a newer one gets the guide's fallback or is a progressive
  enhancement.

## Truthfulness

- An unknown or missing value reads "unknown", never "fine"; a blank is not zero.
- Passing checks are not a rendered page. A report says which it has: code verified, browser
  verified (the screen opened in a real browser at both widths, its navigation walked) or not
  observed. A level is never claimed from the one below it.
- A visual change gets a human's visual yes before it ships.
