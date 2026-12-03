/**
 * DEMO-ONLY sign-in for the Vercel preview (no backend). Not real authentication:
 * the accounts and their passwords are fixed and published in this repo, and the cookie is
 * signed with DEMO_SESSION_SECRET (falls back to a public constant). Real sign-in comes with the AWS backend.
 */
/** Not the labeler app's name (`corpus_demo_session`): cookies are per host, not per port, so on
 * 127.0.0.1 (make local) one shared name made signing in to one site sign the other one out. */
export const DEMO_COOKIE = "corpus_admin_session";

export const DEMO_MODE = process.env.NEXT_PUBLIC_DEMO_MODE === "1";

/** Local mode (`make local`): the same sign-in, but /api/* is proxied to a real Corpus API (lib/local/proxy.ts). */
export const LOCAL_MODE = process.env.NEXT_PUBLIC_LOCAL_MODE === "1";

function secret(): string {
  return process.env.DEMO_SESSION_SECRET || "corpus-demo-not-a-secret";
}

function b64url(buf: ArrayBuffer): string {
  let s = "";
  for (const b of new Uint8Array(buf)) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/** Cookie value for a signed-in demo account: "<username>.<sig>". */
export async function signSession(username: string): Promise<string> {
  const sig = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(`${secret()}:${username}`));
  return `${username}.${b64url(sig)}`;
}

/** Returns the username if the cookie value is a valid demo session, else null. */
export async function verifySession(value: string | undefined): Promise<string | null> {
  if (!value) return null;
  const username = value.split(".")[0];
  if (!username) return null;
  return (await signSession(username)) === value ? username : null;
}

/**
 * Demo accounts: username -> password and the worker id the admin acts as. In local mode the /api proxy
 * sends this id as X-Worker-Id; corpus/localseed seeds the same id (it is also DEFAULT_ADMIN_ID in lib/api.ts).
 */
export const DEMO_ACCOUNTS: Record<string, { password: string; workerId: string }> = {
  admin: { password: "admin", workerId: "00000000-0000-4000-8000-0000000000ad" },
  // a second admin, so two admins can collide on a card (e2e and the demo); same published-password rule
  admin2: { password: "admin2", workerId: "00000000-0000-4000-8000-0000000000bb" },
};
