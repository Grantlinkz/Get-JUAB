# UI Context — Get JUAB (`juab-web`)

The canonical design system lives in [`web/design.md`](../web/design.md). This document summarizes the active UI architecture for quick context loading.

## Stack & Theme

- **Stack**: Next.js 15 App Router (`web/src/app/`), React 19, TypeScript 5.7, Tailwind CSS v4, `@clerk/nextjs` v7, `next-themes`, `lucide-react`, `framer-motion`, and Radix UI primitives (`web/src/components/ui/`).
- **Typography**: `Inter` (primary UI) + `Google Sans Code` (secondary monospace) via `next/font/google`.
- **Theme**: **Light (default)** / **Dark** / **System** powered by `next-themes` (`attribute="class"`, `@custom-variant dark (&:where(.dark, .dark *));`) and semantic CSS variables in `web/src/app/globals.css`. Clerk `appearance` syncs live with the active theme.
- **Account & Theme Controls**: Inside the Clerk `UserButton` popover menu (`AppUserButton.tsx`): **Settings**, **Change profile picture** (`user.setProfileImage`), **Light**, **Dark**, **System**, **Manage account**, and **Sign out**.

## Brand & Copy Rules

- **Original Logo & Favicon**: Bespoke SVG mark in `web/src/components/brand/JuabLogo.tsx` and `web/src/app/icon.svg`.
- **Non-Technical Copy**: No `v1.2`, `Tailscale HITL`, or `Triage` in user-facing UI.
  - `Lead Queue` → **`Jobs`** / **`Job Matches`**
  - `Observability` → **`History`**
  - `Refresh` text button → icon-only **`RefreshCw`** button

## Routes

- **`/` (Public Landing when signed out / `Job Matches` when signed in)**: `web/src/middleware.ts` treats `/` as public while protecting all workspace and API routes.
- **`/sign-in`, `/sign-up`**: Split-screen `AuthShell` with flush Clerk form (left) and cohesive editorial illustration `web/public/auth-illustration.jpg` (right).
- **`/leads/[job_id]`** & **`/leads/[job_id]/handoff`**: Per-bullet diff review, PDF preview, dwell timer, and handoff/reconciliation.
- **`/resumes`**: Multi-resume profile manager (max 5 slots) with clean `No file chosen` display box (no redundant native `Choose File` button).
- **`/observability`** *(labeled **History** in UI)*: Spend, Budget Governor (`<= $50/mo`), quality metrics, and connector health.
- **`/settings`** *(opened from Clerk `UserButton` menu)*: `Profile & Region` (default), `API Keys (BYOK)` **(visible & accessible only when `profile?.plan === "flexible"`)**, `Models & Budget`, `Plan & Billing`.
- **`/onboarding`**: Region, timezone, working hours, and board preferences.
