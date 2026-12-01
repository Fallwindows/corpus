"use client";

// DEMO-ONLY sign-in page (see src/lib/demo/session.ts). Account: admin / admin.
import { Suspense, useState } from "react";
import { useSearchParams } from "next/navigation";

function SignInForm() {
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
      if (r.status === 401) { setError("Wrong username or password."); return; }
      if (!r.ok) { setError("Could not sign in. Check your connection and try again."); return; }
      // Full navigation so the middleware sees the new cookie (no cached client-side redirect).
      window.location.assign(next);
    } catch {
      setError("Could not sign in. Check your connection and try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={submit} className="demo-signin" data-testid="demo-login">
      <h1>Sign in to the admin demo</h1>
      <p className="demo-signin-note">Demo account: username <b>admin</b>, password <b>admin</b>. Demo data only.</p>
      <label htmlFor="demo-username">Username</label>
      <input id="demo-username" name="username" autoComplete="username" autoCapitalize="none" spellCheck={false}
        value={user} onChange={(e) => setUser(e.target.value)} data-testid="demo-username" />
      <label htmlFor="demo-password">Password</label>
      <input id="demo-password" name="password" type="password" autoComplete="current-password"
        value={pass} onChange={(e) => setPass(e.target.value)} data-testid="demo-password" />
      {error && <p role="alert" className="demo-signin-error">{error}</p>}
      <button type="submit" disabled={busy} data-testid="demo-signin">{busy ? "Signing in…" : "Sign in"}</button>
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
