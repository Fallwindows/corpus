/**
 * DEMO-ONLY sign-in for the Vercel preview (no backend). Not real authentication:
 * the accounts and their passwords are fixed and published in this repo, and the cookie is
 * signed with DEMO_SESSION_SECRET (falls back to a public constant). Real sign-in comes with the AWS backend.
 */
export const DEMO_COOKIE = "corpus_demo_session";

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
 * Demo accounts: username -> password and the worker it signs in as. The same fixed ids are seeded in the
 * demo fake API (lib/demo/fakeApi.ts) and, in local mode, by corpus/localseed (test = standard labeler,
 * reviewer = reviewer). Change them in both places together.
 */
export const DEMO_ACCOUNTS: Record<string, { password: string; workerId: string }> = {
  test: { password: "test", workerId: "22222222-2222-4222-8222-222222222222" },
  reviewer: { password: "reviewer", workerId: "33333333-3333-4333-8333-333333333333" },
};
