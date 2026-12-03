import type { Metadata, Viewport } from "next";
import { Geist } from "next/font/google";
import type { ReactNode } from "react";
import { AppProvider } from "@/components/AppProvider";
import { DemoBanner, RefusedBanner, Toasts, TopBar } from "@/components/Chrome";
import "./globals.css";

// Self-hosted at build time by next/font (no runtime request to Google); falls back to the system stack.
const geist = Geist({ subsets: ["latin"], variable: "--font-geist", display: "swap" });

export const metadata: Metadata = {
  title: "Corpus Labeler",
  description: "Label photos and video for Corpus.",
  manifest: "/manifest.webmanifest",
  icons: { icon: [{ url: "/site/favicon.svg", type: "image/svg+xml" }], apple: "/icon-192.png" },
  appleWebApp: { capable: true, title: "Corpus", statusBarStyle: "default" },
  robots: { index: false, follow: false },
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  themeColor: "#ffffff",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en" className={geist.variable}>
      <body>
        <AppProvider>
          <DemoBanner />
          <TopBar />
          <RefusedBanner />
          <main className="main" id="main">{children}</main>
          <Toasts />
        </AppProvider>
      </body>
    </html>
  );
}
