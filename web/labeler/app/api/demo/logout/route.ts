// DEMO-ONLY sign-out: clears the demo session cookie and returns to the sign-in page.
import { DEMO_COOKIE } from "@/lib/demo/session";

export const dynamic = "force-dynamic";

function clear(req: Request, redirect: boolean): Response {
  const headers = new Headers({ "Set-Cookie": `${DEMO_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0` });
  if (redirect) { headers.set("Location", new URL("/signin", req.url).toString()); return new Response(null, { status: 303, headers }); }
  return new Response(null, { status: 204, headers });
}
export const GET = (req: Request) => clear(req, true);
export const POST = (req: Request) => clear(req, false);
