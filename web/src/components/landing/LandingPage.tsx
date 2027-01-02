"use client";

import { motion } from "framer-motion";
import { ArrowRight, CheckCircle2, Compass, FileCheck2, ShieldCheck } from "lucide-react";
import Link from "next/link";
import { JuabLogo } from "@/components/brand/JuabLogo";
import { ThemeToggleButton } from "@/components/layout/ThemeToggleButton";
import { Button } from "@/components/ui/button";
import { smoothEase } from "@/components/ui/motion";

const STEPS = [
  {
    icon: Compass,
    title: "Find roles that fit",
    description:
      "See remote openings that match your skills, location, and preferred working hours without digging through endless job boards.",
  },
  {
    icon: FileCheck2,
    title: "Tailor your resume honestly",
    description:
      "Highlight the most relevant parts of your real experience for each job—never inventing skills or inflating your numbers.",
  },
  {
    icon: ShieldCheck,
    title: "Review before you send",
    description:
      "Check every suggested update side by side, make quick edits if you like, and approve applications on your own terms.",
  },
] as const;

export function LandingPage() {
  return (
    <div className="relative min-h-screen overflow-hidden bg-background text-foreground">
      {/* Subtle ambient background glow */}
      <div
        aria-hidden="true"
        className="pointer-events-none fixed inset-x-0 -top-40 -z-10 mx-auto h-[520px] max-w-4xl rounded-full bg-accent/10 blur-3xl dark:bg-accent/12"
      />

      {/* Minimal public header */}
      <header className="sticky top-0 z-30 border-b border-border/70 bg-surface/80 backdrop-blur-md">
        <div className="mx-auto flex h-16 max-w-6xl items-center justify-between px-4 sm:px-6">
          <Link href="/" className="transition-opacity hover:opacity-90">
            <JuabLogo size={30} />
          </Link>
          <div className="flex items-center gap-2 sm:gap-3">
            <ThemeToggleButton />
            <Button asChild variant="ghost" size="sm">
              <Link href="/sign-in">Sign in</Link>
            </Button>
            <Button asChild size="sm">
              <Link href="/sign-up">Get started</Link>
            </Button>
          </div>
        </div>
      </header>

      {/* Hero section */}
      <section className="mx-auto max-w-6xl px-4 pb-20 pt-20 sm:px-6 sm:pt-28">
        <div className="mx-auto max-w-3xl text-center">
          <motion.div
            initial={{ opacity: 0, y: 12 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.35, ease: smoothEase }}
            className="mb-6 inline-flex items-center gap-2 rounded-full border border-accent-border bg-accent-soft px-3.5 py-1 text-xs font-medium text-accent"
          >
            <CheckCircle2 className="h-3.5 w-3.5" />
            <span>Calm, honest job applications</span>
          </motion.div>

          <motion.h1
            initial={{ opacity: 0, y: 16 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.4, delay: 0.06, ease: smoothEase }}
            className="text-4xl font-semibold tracking-tight text-foreground sm:text-6xl"
          >
            Find roles that fit.{" "}
            <span className="text-accent">Apply with confidence.</span>
          </motion.h1>

          <motion.p
            initial={{ opacity: 0, y: 16 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.4, delay: 0.14, ease: smoothEase }}
            className="mx-auto mt-6 max-w-2xl text-base leading-relaxed text-muted sm:text-lg"
          >
            Get JUAB gathers matching remote jobs, polishes your resume using only
            your real experience, and waits for your okay before anything is sent.
          </motion.p>

          <motion.div
            initial={{ opacity: 0, y: 16 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.4, delay: 0.22, ease: smoothEase }}
            className="mt-9 flex flex-wrap items-center justify-center gap-3"
          >
            <Button asChild size="lg">
              <Link href="/sign-up">
                Create free account
                <ArrowRight className="h-4 w-4" />
              </Link>
            </Button>
            <Button asChild variant="secondary" size="lg">
              <Link href="/sign-in">Sign in</Link>
            </Button>
          </motion.div>
        </div>

        {/* Clean visual preview card */}
        <motion.div
          initial={{ opacity: 0, y: 24, scale: 0.98 }}
          animate={{ opacity: 1, y: 0, scale: 1 }}
          transition={{ duration: 0.55, delay: 0.3, ease: smoothEase }}
          className="mx-auto mt-16 max-w-4xl overflow-hidden rounded-2xl border border-border bg-surface p-2 shadow-xl shadow-slate-900/5 dark:shadow-black/30"
        >
          <div className="grid gap-4 rounded-xl bg-surface-elevated/60 p-6 sm:grid-cols-3 sm:p-8">
            <div className="rounded-xl border border-border bg-surface p-4 shadow-2xs">
              <p className="text-xs font-medium text-muted">Matched today</p>
              <p className="mt-2 font-mono text-3xl font-semibold text-foreground">12</p>
              <p className="mt-1 text-xs text-accent">Open to your timezone</p>
            </div>
            <div className="rounded-xl border border-border bg-surface p-4 shadow-2xs">
              <p className="text-xs font-medium text-muted">Waiting for review</p>
              <p className="mt-2 font-mono text-3xl font-semibold text-foreground">4</p>
              <p className="mt-1 text-xs text-warning">Ready for a quick check</p>
            </div>
            <div className="rounded-xl border border-border bg-surface p-4 shadow-2xs">
              <p className="text-xs font-medium text-muted">Applications sent</p>
              <p className="mt-2 font-mono text-3xl font-semibold text-foreground">18</p>
              <p className="mt-1 text-xs text-muted">Every one approved by you</p>
            </div>
          </div>
        </motion.div>
      </section>

      {/* How it works */}
      <section className="border-t border-border bg-surface/50 py-20">
        <div className="mx-auto max-w-6xl px-4 sm:px-6">
          <div className="mx-auto max-w-2xl text-center">
            <h2 className="text-2xl font-semibold tracking-tight text-foreground sm:text-3xl">
              How it works
            </h2>
            <p className="mt-3 text-sm text-muted sm:text-base">
              Three simple steps to go from scrolling job boards to sending thoughtful applications.
            </p>
          </div>

          <div className="mt-12 grid gap-6 md:grid-cols-3">
            {STEPS.map((step, index) => {
              const Icon = step.icon;
              return (
                <motion.div
                  key={step.title}
                  initial={{ opacity: 0, y: 18 }}
                  whileInView={{ opacity: 1, y: 0 }}
                  viewport={{ once: true, amount: 0.25 }}
                  transition={{ duration: 0.4, delay: index * 0.08, ease: smoothEase }}
                  className="rounded-2xl border border-border bg-surface p-6 shadow-xs transition-transform duration-200 hover:-translate-y-0.5"
                >
                  <div className="inline-flex h-10 w-10 items-center justify-center rounded-xl bg-accent-soft text-accent">
                    <Icon className="h-5 w-5" />
                  </div>
                  <h3 className="mt-4 text-base font-semibold text-foreground">
                    {step.title}
                  </h3>
                  <p className="mt-2 text-sm leading-relaxed text-muted">
                    {step.description}
                  </p>
                </motion.div>
              );
            })}
          </div>
        </div>
      </section>

      {/* Simple bottom CTA & footer */}
      <footer className="border-t border-border bg-background py-12">
        <div className="mx-auto flex max-w-6xl flex-col items-center justify-between gap-6 px-4 sm:flex-row sm:px-6">
          <JuabLogo size={26} />
          <p className="text-sm text-muted">
            Built to keep your job search calm, honest, and in your control.
          </p>
          <div className="flex items-center gap-4 text-sm">
            <Link href="/sign-in" className="text-muted transition hover:text-foreground">
              Sign in
            </Link>
            <Link href="/sign-up" className="font-medium text-accent hover:underline">
              Create account
            </Link>
          </div>
        </div>
      </footer>
    </div>
  );
}
