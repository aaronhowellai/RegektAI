# Design System — RegektAI Dashboard

Grounded in OpenAI's editorial web visual grammar (`openai.com/about/`, `openai.com/index/`) and reductive UX principles: clarity, high typographic contrast, generous whitespace, and progressive disclosure.

## Typography

From Google Fonts:
- **Single-family sans (`Inter`):** Mirrors OpenAI's pure single-font editorial pages (`OpenAI Sans`).
  - Headings: weight `500` (medium, never heavy `700`/`800`) with tight negative tracking (`-0.03em` on H1, `-0.025em` on H2/H3) and tight line-height (`1.08–1.2`).
  - Body: weight `400`, `15px–16px`, line-height `1.6`.
  - Numbers, costs, scores, and table columns: `Inter` with `font-variant-numeric: tabular-nums` (no monospace font outside literal code snippets).

## Color Tokens

Chrome, navigation, and primary actions remain strictly **monochrome**. Color is reserved exclusively for data series (the 3 verticals) and alerts.

| Role | Light Mode | Dark Mode | Usage |
|---|---|---|---|
| Page canvas | `#FFFFFF` | `#000000` | Full page background |
| Surface card | `#F5F5F5` | `#181818` | KPI cards, panels, disclosure drawers |
| Surface hover / pill | `#ECECEC` / `rgba(0,0,0,0.04)` | `#212121` / `rgba(255,255,255,0.08)` | Interactive pills, hover states |
| Ink primary | `#000000` | `#FFFFFF` | Headings, primary values |
| Ink muted | `#5D5D5D` | `#AFAFAF` | Labels, metadata, sublines |
| Primary action | `#000000` (ink `#FFFFFF`) | `#FFFFFF` (ink `#000000`) | Active pill tab |
| Vertical 1 (`previous_job_parity`) | `#2C67C5` (OpenAI Blue) | `#2C67C5` | Chart bar & legend dot |
| Vertical 2 (`junior_ai`) | `#F6C543` (text `#95611F`) | `#F6C543` (text `#FAE598`) | Chart bar & legend dot |
| Vertical 3 (`ai_startup`) | `#53B559` (text `#2C6732`) | `#53B559` (text `#9FDDB1`) | Chart bar & legend dot |
| Alert / Hard KO | `#DE282F` (Signal Red) | `#DE282F` | Failure / KO indicators only |

## Surfaces & Layout

- **Single-page vertical scroll:** `max-width: 1440px` (matching `openai.com`'s container width), centered, generous editorial spacing (`64px–80px` between major bands).
- **Card geometry:** `12px` border-radius on outlined panels (matching `platform.openai.com`), `9999px` full pills for nav anchors, tab switches, and currency selector.
- **OpenAI Platform outlined surfaces:** Transparent cards and secondary pills on `#FFFFFF` / `#000000` canvas with crisp hairline `1px` borders (`rgba(0,0,0,0.10)`–`0.16` light, `rgba(255,255,255,0.12)`–`0.20` dark), zero drop shadows, zero gradients. Active states (`Lead`, selected tab, expanded toggle) use solid monochrome primary fill.
- **Progressive disclosure:** Default view shows only high-signal P0 metrics. Secondary details (company-level breakdown, rubric weights, KO rules, Pareto model evals) live behind pill tabs or expandable `<details>`/button disclosures.

## Anti-Slop Checklist (Mandatory Before Handoff)

- No colored/tinted page backgrounds, glowing gradients, or heavy box-shadows.
- No decorative icons, badges, or fake sparklines.
- No hardcoded numbers in JSX — every metric, weight, threshold, and FX rate flows from `/api/metrics`.
- Full keyboard accessibility (`role="tablist"`, `aria-selected`, visible focus ring) and responsive single-column collapse below `768px`.
