"use client";
import Link from "next/link";
import { usePathname } from "next/navigation";
import type { ReactNode } from "react";
import { useAdminSession } from "@/lib/admin";
import { useI18n, type Key } from "@/lib/i18n";

const NAV: { href: string; key: Key }[] = [
  { href: "/", key: "nav.overview" },
  { href: "/resolve", key: "nav.resolve" },
  { href: "/disputes", key: "nav.disputes" },
  { href: "/projects", key: "nav.projects" },
  { href: "/workers", key: "nav.workers" },
  { href: "/progress", key: "nav.progress" },
  { href: "/routing", key: "nav.routing" },
];

export function Shell({ children }: { children: ReactNode }) {
  const { t, lang, setLang } = useI18n();
  const path = usePathname();
  const signin = path === "/signin";
  const bare = path === "/resolve" || path.startsWith("/resolve/"); // Rapid Resolve owns the whole screen
  const { admin, ready } = useAdminSession();
  // pages read the admin id (X-Worker-Id) when they load, so they wait for the session
  const body = ready || signin ? children : null;

  if (bare) return <main id="main" className="rr-root">{body}</main>;

  return (
    <>
      <a href="#main" className="skip">
        {t("shell.skip")}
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
          {admin && (
            <span className="who" data-testid="signed-in-as" title={admin.worker_id}>
              {t("admin.signedInAs")} <b>{admin.username}</b>
            </span>
          )}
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
      <main id="main">{body}</main>
    </>
  );
}
