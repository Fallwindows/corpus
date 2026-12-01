"use client";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState, type ReactNode } from "react";
import { getAdminId, setAdminId, DEFAULT_ADMIN_ID } from "@/lib/api";
import { useI18n, type Key } from "@/lib/i18n";

const NAV: { href: string; key: Key }[] = [
  { href: "/", key: "nav.overview" },
  { href: "/disputes", key: "nav.disputes" },
  { href: "/workers", key: "nav.workers" },
  { href: "/routing", key: "nav.routing" },
];

export function Shell({ children }: { children: ReactNode }) {
  const { t, lang, setLang } = useI18n();
  const path = usePathname();
  const signin = path === "/signin";
  const [adminId, setId] = useState(DEFAULT_ADMIN_ID);
  useEffect(() => setId(getAdminId()), []);

  return (
    <>
      <a href="#main" className="skip">
        Skip to content
      </a>
      <header className="topbar">
        <Link href="/" className="brand" aria-label={t("appName")}>
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src="/corpus.svg" alt="" width={125} height={28} />
          <span className="brand-tag">Admin</span>
        </Link>
        {!signin && (<>
        <nav aria-label={t("nav.main")}>
          <ul>
            {NAV.map((n) => {
              const active = n.href === "/" ? path === "/" : path.startsWith(n.href);
              return (
                <li key={n.href}>
                  <Link href={n.href} aria-current={active ? "page" : undefined} className={active ? "active" : ""}>
                    {t(n.key)}
                  </Link>
                </li>
              );
            })}
          </ul>
        </nav>
        <div className="top-tools">
          <label className="inline">
            <span className="sr-only">{t("admin.id")}</span>
            <input
              className="mono id-input"
              value={adminId}
              spellCheck={false}
              title={t("admin.id")}
              aria-label={t("admin.id")}
              onChange={(e) => {
                setId(e.target.value);
                setAdminId(e.target.value.trim());
              }}
            />
          </label>
          <div role="group" aria-label={t("lang.label")} className="seg">
            {(["en", "es"] as const).map((l) => (
              <button key={l} type="button" aria-pressed={lang === l} onClick={() => setLang(l)}>
                {l.toUpperCase()}
              </button>
            ))}
          </div>
        </div>
        </>)}
      </header>
      <main id="main">{children}</main>
    </>
  );
}
