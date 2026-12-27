# UI Context — Get JUAB (`juab-web` v1.1)

## Theme

Dark-only (`color-scheme: dark` in `web/src/app/globals.css`), no light mode. The design language is a high-signal, low-noise Tailscale-only HITL triage and observability workspace (`UTC+1` / `Africa/Lagos`) built for rapid human-in-the-loop resume diffing, geo/execution adjudication, and Budget Governor (`<= $50/month`) monitoring.

## Colors

Styled with Tailwind CSS v4 (`@import "tailwindcss";`) using `slate` neutrals and semantic status accents (`emerald`, `amber`, `rose`). `globals.css` sets the root `body` defaults; UI components use Tailwind utility classes rather than hardcoded hex values.

| Role | Token / Class | Value / Purpose |
| :--- | :--- | :--- |
| Page background | `body` / `bg-slate-950` | `#090d16` / `#020617` |
| Layered surface | `bg-slate-900/60`, `bg-slate-900/80` | Cards, filter panels, sticky header (`backdrop-blur`) |
| Elevated / control surface | `bg-slate-800` | Buttons, neutral state badges, progress tracks |
| Primary text | `body` / `text-slate-100`, `text-white` | `#e5e7eb` / `#f1f5f9` |
| Muted text | `text-slate-400`, `text-slate-300` | Subtitles, table headers, metadata labels |
| Primary accent & success | `text-emerald-400`, `emerald-500/*` | Brand title, `CONFIRMED` / `SUBMITTED`, `ENTAILED`, budget bar |
| Attention / warning | `amber-500/*`, `text-amber-300` | `HITL_ATTENTION_STATES`, `EXAGGERATED`, `THROTTLED` |
| Error / rejection | `rose-500/*`, `text-rose-300` | `FAILED`, `GEO_REJECTED`, `EXPIRED`, `UNSUPPORTED`, error alerts |
| Border | `border-slate-800`, `border-slate-700` | Panel dividers, inputs, buttons |

## Typography

| Role | Font Stack | Usage |
| :--- | :--- | :--- |
| UI text | System sans-serif (`ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif`) | Body copy, headings, tables, forms (`antialiased`) |
| Code / IDs / metrics | `font-mono` (system monospace) | `job_id`, `bullet_id`, URLs, currency/spend figures |

## Border Radius

| Context | Class |
| :--- | :--- |
| Nav links / inline chips | `rounded` |
| Status & verdict badges | `rounded-full` (status pill), `rounded-md` / `rounded` (table badges) |
| Buttons, inputs, alerts | `rounded-lg` |
| Cards, filter bars, diff panels | `rounded-xl` |

## Component Library

- **Stack**: Next.js 15 App Router (`web/src/app/`), React 19, TypeScript 5.7, and Tailwind CSS v4 (`@tailwindcss/postcss`).
- **Components**: Custom lightweight React components styled directly with Tailwind utilities—no external UI kit (no shadcn/ui or Radix dependency).
- **API & Types**: Typed client functions in `web/src/lib/api.ts` and shared domain contracts in `web/src/lib/types.ts`, proxied to `juab-core` via `web/src/app/api/[...path]/route.ts` (never exposing backend secrets to the browser).

## Layout Patterns

- **Top Navigation (`web/src/app/layout.tsx`)**: Full-width header with `border-b border-slate-800 bg-slate-900/80 backdrop-blur`, `max-w-7xl` container, `Get JUAB v1.1` brand link, `Lead Queue` (`/`), `Resumes` (`/resumes`), and `Observability` (`/observability`) nav links, and a `Tailscale HITL · UTC+1` pill.
- **Lead Queue (`/`, `web/src/app/page.tsx`)**: Header with attention count + `Refresh` action, unconfirmed-profile warning banner, 3-column filter bar (`State`, `Channel`, `Archetype`), and a paginated (`25/page`) lead table with semantic state badges.
- **Lead Diff & HITL Triage (`/leads/[job_id]`, `web/src/app/leads/[job_id]/page.tsx`)**: Live dwell-time counter (flagging `< 10s` rubber-stamping), `GeoEvaluation` & PDF metadata summary, side-by-side/per-bullet `master_resume.json` vs. tailored diff cards with NLI verdict badges, and state-gated HITL action forms (`approve`, `reject`, `geo-review`, `channel`, `screening-answer`, `reconcile`).
- **Playwright Handoff & Session Recovery (`/leads/[job_id]/handoff`, `web/src/app/leads/[job_id]/handoff/page.tsx`)**: Tailscale-only handoff instructions for refreshing authenticated `storage_state` (`auth_refresh`) and completing or reconciling paused applications.
- **Resume Profiles (`/resumes`, `web/src/app/resumes/page.tsx`)**: Multi-resume profile manager (max 5 active slots) supporting `.pdf`/`.docx`/`.txt`/`.json` upload and in-place replacement, entailed keyword management/regeneration, per-bullet ground-truth editing, confirmation toggling, and archive/delete.
- **Observability (`/observability`, `web/src/app/observability/page.tsx`)**: 4-column KPI grid (Monthly Spend vs. `<= $50/mo` Budget Governor bar, Daily Variable Spend + Tier B throttle status, NLI False Rejection / Fallback-to-Master rates, Median Dwell Time) plus funnel counts and connector health tables.

## Icons

No external icon library is used; status and actions rely on concise text labels, semantic color badges, and `rounded-full` status pills.
