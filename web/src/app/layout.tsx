import type { Metadata } from "next";
import { Google_Sans_Code, Inter } from "next/font/google";
import { TopNav } from "@/components/layout/TopNav";
import { AppProviders } from "@/components/providers/AppProviders";
import "./globals.css";

const inter = Inter({
  subsets: ["latin"],
  variable: "--font-inter",
  display: "swap",
});

const googleSansCode = Google_Sans_Code({
  subsets: ["latin"],
  variable: "--font-google-sans-code",
  display: "swap",
});

export const metadata: Metadata = {
  title: "Get JUAB — Find roles that fit. Apply with confidence.",
  description:
    "Discover matching remote jobs, tailor your resume truthfully, and review every application before it is sent.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html
      lang="en"
      suppressHydrationWarning
      className={`${inter.variable} ${googleSansCode.variable}`}
    >
      <body className="min-h-screen bg-background text-foreground antialiased">
        <AppProviders>
          <TopNav />
          <main className="w-full">{children}</main>
        </AppProviders>
      </body>
    </html>
  );
}
