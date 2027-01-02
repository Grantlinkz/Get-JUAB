"use client";

import { ClerkProvider } from "@clerk/nextjs";
import { MotionConfig } from "framer-motion";
import { ThemeProvider, useTheme } from "next-themes";
import type { ReactNode } from "react";

function ThemedClerkProvider({ children }: { children: ReactNode }) {
  const { resolvedTheme } = useTheme();
  const isDark = resolvedTheme === "dark";

  return (
    <ClerkProvider
      appearance={{
        variables: isDark
          ? {
              colorPrimary: "#10b981",
              colorBackground: "#0f172a",
              colorForeground: "#f1f5f9",
              colorMutedForeground: "#94a3b8",
              colorInput: "#070b14",
              colorInputForeground: "#f8fafc",
              colorBorder: "#1e293b",
              borderRadius: "0.625rem",
            }
          : {
              colorPrimary: "#059669",
              colorBackground: "#ffffff",
              colorForeground: "#0f172a",
              colorMutedForeground: "#475569",
              colorInput: "#f8fafc",
              colorInputForeground: "#0f172a",
              colorBorder: "#e2e8f0",
              borderRadius: "0.625rem",
            },
        elements: {
          userButtonPopoverCard: isDark
            ? "border border-slate-800 bg-slate-900 shadow-2xl"
            : "border border-slate-200 bg-white shadow-xl",
          userButtonPopoverActionButton: isDark
            ? "text-slate-200 hover:bg-slate-800"
            : "text-slate-700 hover:bg-slate-100",
          userButtonPopoverFooter: isDark
            ? "border-t border-slate-800 bg-slate-900"
            : "border-t border-slate-200 bg-slate-50",
        },
      }}
    >
      {children}
    </ClerkProvider>
  );
}

export function AppProviders({ children }: { children: ReactNode }) {
  return (
    <ThemeProvider
      attribute="class"
      defaultTheme="light"
      enableSystem={true}
      disableTransitionOnChange={false}
    >
      <MotionConfig reducedMotion="user">
        <ThemedClerkProvider>{children}</ThemedClerkProvider>
      </MotionConfig>
    </ThemeProvider>
  );
}
