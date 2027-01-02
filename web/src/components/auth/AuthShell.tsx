"use client";

import { motion } from "framer-motion";
import Image from "next/image";
import Link from "next/link";
import type { ReactNode } from "react";
import { JuabLogo } from "@/components/brand/JuabLogo";
import { ThemeToggleButton } from "@/components/layout/ThemeToggleButton";
import { smoothEase } from "@/components/ui/motion";

export function AuthShell({ children }: { children: ReactNode }) {
  return (
    <div className="flex min-h-screen flex-col items-center justify-center bg-background px-4 py-8 sm:px-6">
      <motion.div
        initial={{ opacity: 0, y: 14, scale: 0.99 }}
        animate={{ opacity: 1, y: 0, scale: 1 }}
        transition={{ duration: 0.38, ease: smoothEase }}
        className="grid w-full max-w-5xl overflow-hidden rounded-3xl border border-border bg-surface shadow-2xl shadow-slate-900/5 dark:shadow-black/40 lg:grid-cols-2"
      >
        {/* Left half: flush Clerk auth form */}
        <div className="flex flex-col justify-between p-6 sm:p-10">
          <div className="flex items-center justify-between">
            <Link href="/" className="transition-opacity hover:opacity-90">
              <JuabLogo size={28} />
            </Link>
            <ThemeToggleButton />
          </div>

          <div className="my-8 flex w-full items-center justify-center">
            {children}
          </div>

          <p className="text-center text-xs text-subtle">
            <Link href="/" className="transition hover:text-foreground">
              &larr; Back to home
            </Link>
          </p>
        </div>

        {/* Right half: cohesive editorial illustration */}
        <div className="relative hidden p-3 lg:flex">
          <div className="relative h-full min-h-[540px] w-full overflow-hidden rounded-2xl bg-surface-elevated">
            <Image
              src="/auth-illustration.jpg"
              alt="Calm horizon illustration"
              fill
              priority
              sizes="(min-width: 1024px) 50vw, 0vw"
              className="object-cover"
            />
            <div className="absolute inset-0 bg-gradient-to-t from-slate-950/60 via-transparent to-transparent" />
            <div className="absolute bottom-6 left-6 right-6 text-white">
              <p className="text-lg font-medium tracking-tight">
                Calm, honest job applications.
              </p>
              <p className="mt-1 text-sm text-white/80">
                Every role matched to your schedule. Every application approved by you.
              </p>
            </div>
          </div>
        </div>
      </motion.div>
    </div>
  );
}
