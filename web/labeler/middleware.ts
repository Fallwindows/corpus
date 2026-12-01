// DEMO-ONLY gate: in demo mode (no CORPUS_API_URL at build time) every page and API call needs the demo
// session cookie from /api/demo/login. In proxy mode this middleware does nothing; real auth comes with the backend.
import { NextResponse, type NextRequest } from "next/server";
import { DEMO_COOKIE, DEMO_MODE, verifySession } from "@/lib/demo/session";

const PUBLIC = [/^\/$/, /^\/landing\.html$/, /^\/site\//, /^\/signin\/?$/, /^\/api\/demo\//, /^\/api\/(healthz|readyz)$/, /^\/sw\.js$/, /^\/manifest\.webmanifest$/, /^\/icon/, /^\/favicon/];

export async function middleware(req: NextRequest) {
  if (!DEMO_MODE) return NextResponse.next();
  const { pathname, search } = req.nextUrl;
  if (PUBLIC.some((re) => re.test(pathname))) return NextResponse.next();
  if (await verifySession(req.cookies.get(DEMO_COOKIE)?.value)) return NextResponse.next();
  if (pathname.startsWith("/api/")) {
    return NextResponse.json({ error: { code: "SIGN_IN_REQUIRED", message: "Sign in first." } }, { status: 401 });
  }
  const url = req.nextUrl.clone();
  url.pathname = "/signin";
  url.search = pathname === "/" ? "" : `?next=${encodeURIComponent(pathname + search)}`;
  return NextResponse.redirect(url);
}

export const config = { matcher: ["/((?!_next/static|_next/image).*)"] };
