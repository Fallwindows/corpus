import type { Metadata } from "next";
import type { ReactNode } from "react";
import { I18nProvider } from "@/lib/i18n";
import { Shell } from "@/components/Shell";
import { Geist, Geist_Mono } from "next/font/google";
import "./globals.css";

const geist = Geist({ subsets: ["latin"], variable: "--font-geist", display: "swap" });
const geistMono = Geist_Mono({ subsets: ["latin"], variable: "--font-geist-mono", display: "swap" });

export const metadata: Metadata = {
  title: "Corpus Admin",
  description: "Corpus labeling service: admin dashboard",
  icons: { icon: "/favicon.svg" },
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en" className={`${geist.variable} ${geistMono.variable}`}>
      <body>
        {process.env.NEXT_PUBLIC_DEMO_MODE === "1" && (
          <div className="demo-banner" role="note" data-testid="demo-banner">
            Demo data — not connected to a real backend
            {/* full navigation on purpose: an API route clears the cookie and redirects */}
            {/* eslint-disable-next-line @next/next/no-html-link-for-pages */}
            <a href="/api/demo/logout" data-testid="demo-signout">Sign out</a>
          </div>
        )}
        <I18nProvider>
          <Shell>{children}</Shell>
        </I18nProvider>
      </body>
    </html>
  );
}
