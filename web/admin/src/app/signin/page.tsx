"use client";

// DEMO-ONLY sign-in page (see src/lib/demo/session.ts). Account: admin / admin.
import { Suspense, useState } from "react";
import { useSearchParams } from "next/navigation";
import { useI18n } from "@/lib/i18n";

function SignInForm() {
  const { t, lang, setLang } = useI18n();
  const params = useSearchParams();
  const [user, setUser] = useState("");
  const [pass, setPass] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const next = (() => {
    const n = params.get("next") || "/";
    return n.startsWith("/") && !n.startsWith("//") ? n : "/";
  })();

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const r = await fetch("/api/demo/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username: user, password: pass }),
      });
      if (r.status === 401) { setError(t("signin.wrong")); return; }
      if (!r.ok) { setError(t("signin.fail")); return; }
      // Full navigation so the middleware sees the new cookie (no cached client-side redirect).
      window.location.assign(next);
    } catch {
      setError(t("signin.fail"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={submit} className="demo-signin" data-testid="demo-login">
      <div role="group" aria-label={t("lang.label")} className="seg" style={{ float: "right" }}>
        {(["en", "es"] as const).map((l) => (
          <button key={l} type="button" aria-pressed={lang === l} onClick={() => setLang(l)}>{l.toUpperCase()}</button>
        ))}
      </div>
      <h1>{t("signin.title")}</h1>
      <p className="demo-signin-note">{t("signin.note", { u: "admin", p: "admin" })}</p>
      <label htmlFor="demo-username">{t("signin.user")}</label>
      <input id="demo-username" name="username" autoComplete="username" autoCapitalize="none" spellCheck={false}
        value={user} onChange={(e) => setUser(e.target.value)} data-testid="demo-username" />
      <label htmlFor="demo-password">{t("signin.pass")}</label>
      <input id="demo-password" name="password" type="password" autoComplete="current-password"
        value={pass} onChange={(e) => setPass(e.target.value)} data-testid="demo-password" />
      {error && <p role="alert" className="demo-signin-error">{error}</p>}
      <button type="submit" disabled={busy} data-testid="demo-signin">{busy ? t("signin.busy") : t("signin.submit")}</button>
    </form>
  );
}

export default function SignInPage() {
  return (
    <Suspense fallback={null}>
      <SignInForm />
    </Suspense>
  );
}
