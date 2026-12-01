import type { Metadata } from "next";
import type { ReactNode } from "react";
import { I18nProvider } from "@/lib/i18n";
import { Shell } from "@/components/Shell";
import "./globals.css";

export const metadata: Metadata = { title: "Corpus Admin", description: "Corpus labeling service: admin dashboard" };

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>
        {process.env.NEXT_PUBLIC_DEMO_MODE === "1" && (
          <div className="demo-banner" role="note" data-testid="demo-banner">
            Demo data — not connected to a real backend
          </div>
        )}
        <I18nProvider>
          <Shell>{children}</Shell>
        </I18nProvider>
      </body>
    </html>
  );
}
