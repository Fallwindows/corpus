"use client";
import { useI18n } from "@/lib/i18n";

/** Demo / local banner with the Sign out link (full navigation on purpose: an API route clears the cookie and redirects). */
export function DemoBanner() {
  const { t } = useI18n();
  if (process.env.NEXT_PUBLIC_DEMO_MODE !== "1") return null;
  return (
    <div className="demo-banner" role="note" data-testid="demo-banner">
      {process.env.NEXT_PUBLIC_LOCAL_MODE !== "1" && t("demo.banner")}
      {/* eslint-disable-next-line @next/next/no-html-link-for-pages */}
      <a href="/api/demo/logout" data-testid="demo-signout">{t("common.signOut")}</a>
    </div>
  );
}
