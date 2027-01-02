# Design System — Get JUAB (`juab-web`)

> Canonical visual, brand, motion, and copy specification for the Get JUAB web interface (`web/`).

---

## 1. Design Philosophy

Get JUAB is a calm, high-signal, easy-to-scan workspace for discovering matching jobs, tailoring resumes honestly, and reviewing applications before anything is sent.

- **Default Theme**: **Light** (`defaultTheme="light"`, `enableSystem={true}`), with seamless switching between **Light**, **Dark**, and **System** inside the Clerk account popover menu.
- **Clarity Over Clutter**: Generous spacing, restrained borders, crisp typography, and zero internal engineering jargon in user-facing screens.
- **Purposeful Motion**: Smooth, low-amplitude transitions (`150ms–280ms`) powered by `framer-motion` under `<MotionConfig reducedMotion="user">`.

---

## 2. Brand & Identity (Original Logo & Favicon)

The Get JUAB mark is a **100% original geometric SVG** crafted specifically for this project on a `32 × 32` grid—never sourced from any stock icon set or existing brand.

- **Concept**: A rounded emerald beacon tile containing an abstract interlocking **"J" trajectory arc** meeting a **verified-check upward vertex** and a single **signal node** dot—symbolizing focused job discovery, forward momentum, and human-approved accuracy.
- **Assets**:
  - `web/src/components/brand/JuabLogo.tsx` — React component supporting `markOnly`, `size`, and wordmark (`Get JUAB`).
  - `web/src/app/icon.svg` — Scalable App Router favicon derived from the exact same vector paths.
- **Clearspace**: Minimum `0.5 × mark width` on all sides.
- **Minimum Size**: `16px` (favicon), `28px` (top nav), `36px` (landing/auth hero).

---

## 3. Copy & Tone (Non-Technical Language)

| Avoid (Internal Jargon) | Use (User-Friendly) |
| :--- | :--- |
| `Get JUAB v1.2` | `Get JUAB` |
| `Tailscale HITL` badge | Minimal timezone pill (e.g. `Africa/Lagos`) when available, otherwise hidden |
| `Lead Queue` | `Jobs` |
| `Lead Queue & HITL Triage` | `Job Matches` |
| `needing triage` | `waiting for your review` |
| `Observability` | `History` |
| `Refresh` text button | Icon-only `RefreshCw` button (`aria-label="Refresh"`, tooltip) |
| `ADR-002 Cross-Family Required` | Plain explanation about adding two providers for resume tailoring & checks |
| `"Keys are AES-256-GCM encrypted..."` | Removed |
| `Choose File  No file chosen` | Custom display field showing only `No file chosen` (or filename); **Upload Profile** opens picker when empty |

---

## 4. Color Tokens (Semantic CSS Variables)

| Token | Light Mode (Default) | Dark Mode | Purpose |
| :--- | :--- | :--- | :--- |
| `--background` | `#f8fafc` (`slate-50`) | `#070b14` | Page canvas |
| `--surface` | `#ffffff` (`white`) | `#0f172a` (`slate-900`) | Cards, header, popovers |
| `--surface-elevated` | `#f1f5f9` (`slate-100`) | `#1e293b` (`slate-800`) | Inputs, secondary buttons, hover rows |
| `--border` | `#e2e8f0` (`slate-200`) | `#1e293b` (`slate-800`) | Panel dividers, hairline borders |
| `--border-strong` | `#cbd5e1` (`slate-300`) | `#334155` (`slate-700`) | Control borders, focus contrast |
| `--foreground` | `#0f172a` (`slate-900`) | `#f1f5f9` (`slate-100`) | Primary headings & body text |
| `--muted-foreground` | `#475569` (`slate-600`) | `#94a3b8` (`slate-400`) | Subtitles, metadata, table headers |
| `--accent` | `#059669` (`emerald-600`) | `#10b981` (`emerald-500`) | Brand primary, active states, CTAs |
| `--accent-soft` | `#ecfdf5` (`emerald-50`) | `rgba(16, 185, 129, 0.14)` | Soft success/active pill backgrounds |
| `--warning` | `#d97706` (`amber-600`) | `#fbbf24` (`amber-400`) | Review-needed / attention status |
| `--danger` | `#e11d48` (`rose-600`) | `#fb7185` (`rose-400`) | Errors, rejections, destructive actions |

---

## 5. Typography

| Role | Font Family (`next/font/google`) | Usage |
| :--- | :--- | :--- |
| Primary (UI Sans) | `Inter` | Headings, body, navigation, buttons, forms |
| Secondary (Mono) | `Google Sans Code` | Job IDs, URLs, bullet IDs, spend/cost metrics |

---

## 6. Radius & Elevation

| Context | Class |
| :--- | :--- |
| Inline chips / status pills | `rounded-full` |
| Table badges / nav pill | `rounded-md` / `rounded-lg` |
| Buttons, inputs, alerts | `rounded-lg` |
| Cards, filter panels, tables | `rounded-xl` |
| Split auth container | `rounded-2xl` |

---

## 7. Iconography (`lucide-react`)

- Inline & nav icons: `16px` (`h-4 w-4`)
- Header & button icons: `16px–18px`
- Navigation mapping: `Jobs` (`Briefcase`), `Resumes` (`FileText`), `History` (`History`), `Settings` (`Settings`), `Change profile picture` (`Camera`), `Light` (`Sun`), `Dark` (`Moon`), `System` (`Monitor`).

---

## 8. Motion Language (`framer-motion`)

Wrapped globally in `<MotionConfig reducedMotion="user">`:
- **Active nav & tab indicator**: `layoutId` spring (`stiffness: 420, damping: 34`).
- **Page & section entrances**: Subtle fade + `10px` vertical slide (`duration: 0.26s`, ease `[0.22, 1, 0.36, 1]`).
- **Scroll reveals (Landing Page)**: `whileInView` with `viewport={{ once: true, amount: 0.2 }}`.
- **Progress bars & loading icons**: Smooth width fill on budget bar; `RefreshCw` spins while loading.

---

## 9. Clerk Account Menu (`AppUserButton`)

Inside the Clerk avatar popover menu (`<UserButton.MenuItems>`):
1. **Settings** (`/settings`)
2. **Change profile picture** (native file picker calling `user.setProfileImage({ file })`)
3. **Light** (theme option with active check)
4. **Dark** (theme option with active check)
5. **System** (theme option with active check)
6. **Manage account**
7. **Sign out**

The active theme automatically syncs with `ClerkProvider`'s `appearance` so popovers, modals, and auth forms match Light/Dark seamlessly.

---

## 10. Public Landing Page & Split Auth Layout

- **Landing Page (`/`, when signed out)**: Minimal public header (`Get JUAB` + theme switcher + `Sign in` / `Get started`), animated hero, 3-step *Match → Tailor → Approve* section, and clean footer. All language is non-technical.
- **Split Auth (`/sign-in`, `/sign-up`)**: Centered `max-w-5xl` `rounded-2xl` container with a flush Clerk auth form on the left half (no double border) and one cohesive editorial illustration (`web/public/auth-illustration.jpg`) framed on the right half (`hidden lg:flex`).

---

## 11. Settings Tier Gating

- Default active tab: **Profile & Region**.
- **API Keys (BYOK)** tab is **only visible, available, and clickable when `profile?.plan === "flexible"`**.
- Tabs: `Profile & Region`, `API Keys (BYOK)` *(flexible tier only)*, `Models & Budget`, `Plan & Billing`.
