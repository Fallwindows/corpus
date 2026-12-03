// The signed-in admin (demo and local modes): read from the signed sign-in cookie. Not real authentication.
import { DEMO_ACCOUNTS, DEMO_COOKIE, DEMO_MODE, verifySession } from "@/lib/demo/session";
import { cookieValue } from "@/lib/local/proxy";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

export async function GET(req: Request): Promise<Response> {
  if (!DEMO_MODE) return Response.json({ detail: "Not Found" }, { status: 404 });
  const user = await verifySession(cookieValue(req, DEMO_COOKIE));
  const acct = user ? DEMO_ACCOUNTS[user] : undefined;
  if (!user || !acct) return Response.json({ error: { code: "SIGN_IN_REQUIRED", message: "Sign in first." } }, { status: 401 });
  return Response.json({ username: user, worker_id: acct.workerId }, { headers: { "cache-control": "no-store" } });
}
