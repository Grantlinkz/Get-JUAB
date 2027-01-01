import type { Metadata } from "next";
import Link from "next/link";
import { ClerkProvider, UserButton } from "@clerk/nextjs";
import { CandidateTimezoneBadge } from "@/components/CandidateTimezoneBadge";
import "./globals.css";

export const metadata: Metadata = {
  title: "Get JUAB — Multi-Tenant HITL Review & Observability",
  description: "Clerk-authenticated per-bullet resume diff, BYOK vault, HITL triage, and unit-economics dashboard",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <ClerkProvider>
      <html lang="en">
        <body className="min-h-screen bg-slate-950 text-slate-100 antialiased">
          <header className="border-b border-slate-800 bg-slate-900/80 backdrop-blur">
            <div className="mx-auto flex max-w-7xl items-center justify-between px-4 py-3 sm:px-6">
              <div className="flex items-center gap-6">
                <Link href="/" className="text-lg font-semibold tracking-tight text-emerald-400">
                  Get JUAB v1.2
                </Link>
                <nav className="flex items-center gap-4 text-sm text-slate-300">
                  <Link href="/" className="rounded px-2 py-1 hover:bg-slate-800 hover:text-white">
                    Lead Queue
                  </Link>
                  <Link
                    href="/resumes"
                    className="rounded px-2 py-1 hover:bg-slate-800 hover:text-white"
                  >
                    Resumes
                  </Link>
                  <Link
                    href="/observability"
                    className="rounded px-2 py-1 hover:bg-slate-800 hover:text-white"
                  >
                    Observability
                  </Link>
                  <Link
                    href="/settings"
                    className="rounded px-2 py-1 hover:bg-slate-800 hover:text-white"
                  >
                    Settings
                  </Link>
                </nav>
              </div>
              <div className="flex items-center gap-3">
                <CandidateTimezoneBadge />
                <UserButton />
              </div>
            </div>
          </header>
          <main className="mx-auto max-w-7xl px-4 py-6 sm:px-6">{children}</main>
        </body>
      </html>
    </ClerkProvider>
  );
}
