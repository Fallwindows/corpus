// DEMO-ONLY sign-in (see lib/demo/session.ts). Static route, so it wins over the /api/[...path] catch-all.
import { DEMO_ACCOUNTS, DEMO_COOKIE, DEMO_MODE, signSession } from "@/lib/demo/session";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

export async function POST(req: Request): Promise<Response> {
  if (!DEMO_MODE) return Response.json({ detail: "Not Found" }, { status: 404 });
  let body: { username?: unknown; password?: unknown } = {};
  try { body = await req.json(); } catch { /* empty or invalid body */ }
  const username = typeof body.username === "string" ? body.username.trim().toLowerCase() : "";
  const password = typeof body.password === "string" ? body.password : "";
  const acct = DEMO_ACCOUNTS[username];
  if (!acct || acct.password !== password) {
    return Response.json({ error: { code: "BAD_CREDENTIALS", message: "Wrong username or password." } }, { status: 401 });
  }
  const secure = new URL(req.url).protocol === "https:" ? "; Secure" : "";
  const cookie = `${DEMO_COOKIE}=${await signSession(username)}; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800${secure}`;
  return Response.json({ ok: true, username, worker_id: acct.workerId }, { headers: { "Set-Cookie": cookie } });
}
