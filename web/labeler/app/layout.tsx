import type { Metadata, Viewport } from "next";
import type { ReactNode } from "react";
import { AppProvider } from "@/components/AppProvider";
import { DemoBanner, Toasts, TopBar } from "@/components/Chrome";
import "./globals.css";

export const metadata: Metadata = {
  title: "Corpus Labeler",
  description: "Label photos and video for Corpus.",
  manifest: "/manifest.webmanifest",
  icons: { icon: "/icon.svg", apple: "/icon-192.png" },
  appleWebApp: { capable: true, title: "Corpus", statusBarStyle: "black-translucent" },
  robots: { index: false, follow: false },
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  themeColor: "#23331f",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>
        <AppProvider>
          <DemoBanner />
          <TopBar />
          <main className="main" id="main">{children}</main>
          <Toasts />
        </AppProvider>
      </body>
    </html>
  );
}
