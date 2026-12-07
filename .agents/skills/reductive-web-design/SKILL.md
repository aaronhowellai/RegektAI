---
name: reductive-web-design
description: Anti-slop reductive web design & audit rules for RegektAI React/CSS work (combining OpenAI editorial restraint and Vercel Web Design Guidelines).
---

# Reductive Web Design Audit Skill

Apply these rules before writing or modifying any component in `dashboard/`.

## 1. Pre-Code Decisions
- Confirm every rendered element maps directly to a user-requested requirement in `docs/SPEC.md`. Delete anything speculative.
- Enforce monochrome chrome (`#FFFFFF`/`#000000`/`#F5F5F5`) and reserve color strictly for the 3 verticals (`#2C67C5`, `#F6C543`, `#53B559`) and Hard-KO alerts (`#DE282F`).
- Prefer single-page vertical scroll with generous inter-band whitespace (`64px–80px`) and progressive disclosure (pill tabs, expandable rows) over dense multi-panel grids.

## 2. Typography & Numbers
- Single sans-serif family (`Inter`): headings weight `500`, negative letter-spacing (`-0.025em` to `-0.03em`), never `font-weight: 700+`.
- Numeric metrics, costs, scores, and counts: `Inter` with `font-variant-numeric: tabular-nums` (avoid monospace fonts outside literal code blocks).
- Contrast: WCAG AA minimum (`>= 4.5:1` body text, `>= 3:1` large text); darken Amber (`#95611F`) and Green (`#2C6732`) for small text on light backgrounds.

## 3. Interaction & Accessibility
- Use semantic HTML (`<header>`, `<main>`, `<section>`, `<button>`, `<select>`, `<table>`).
- Tab controls must use `role="tablist"`, `role="tab"`, `aria-selected`, and `role="tabpanel"`.
- Respect `prefers-color-scheme: dark` and `prefers-reduced-motion: reduce`.

## 4. Anti-Slop Rejection List
- Reject: drop shadows, gradient backgrounds, 1px decorative card borders, generic SaaS sidebars, unrequested KPIs, emojis, and hardcoded metrics.
