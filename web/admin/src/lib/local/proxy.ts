/**
 * LOCAL MODE ONLY (`make local`; built with CORPUS_LOCAL_MODE=1, see next.config.ts). Forwards /api/* to the
 * real Corpus API at CORPUS_API_URL and sets the caller's identity from the signed sign-in cookie
 * (lib/demo/session.ts) instead of trusting the browser: the client's X-Worker-Id and any X-Admin header are
 * dropped. Still not real authentication (fixed, published accounts); that comes with the AWS backend.
 * Admin app: every call also carries X-Admin: 1 (the session is the admin account). One exception: GET
 * /v1/workers/me forwards the X-Worker-Id the page asks for, because that is how the admin looks up another
 * worker (lib/api.ts `api.worker`). The labeler app has its own copy (web/labeler/lib/local/proxy.ts).
 */
import { DEMO_ACCOUNTS, DEMO_COOKIE, verifySession } from "@/lib/demo/session";

/** Request headers passed through to the API (everything else, including identity headers, is dropped). */
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const PASS_REQ = ["accept", "accept-language", "content-type", "idempotency-key"];
/** Response headers passed back to the browser. */
const PASS_RES = ["content-type", "retry-after", "idempotent-replay", "date", "cache-control", "location"];

export function cookieValue(req: Request, name: string): string | undefined {
  for (const part of (req.headers.get("cookie") ?? "").split(";")) {
    const i = part.indexOf("=");
    if (i > 0 && part.slice(0, i).trim() === name) return part.slice(i + 1).trim();
  }
  return undefined;
}

/** The worker id of the signed-in account, or null (no or invalid cookie). */
export async function sessionWorkerId(req: Request): Promise<string | null> {
  const user = await verifySession(cookieValue(req, DEMO_COOKIE));
  return user ? DEMO_ACCOUNTS[user]?.workerId ?? null : null;
}

export async function proxyToCorpus(req: Request): Promise<Response> {
  const base = (process.env.CORPUS_API_URL || "").trim().replace(/\/+$/, "");
  const url = new URL(req.url);
  const target = `${base}${url.pathname.replace(/^\/api(?=\/|$)/, "") || "/"}${url.search}`;

  const headers = new Headers();
  for (const h of PASS_REQ) {
    const v = req.headers.get(h);
    if (v !== null) headers.set(h, v);
  }
  const wid = await sessionWorkerId(req);
  if (wid) {
    const asked = req.headers.get("x-worker-id") ?? "";
    const lookup = req.method === "GET" && url.pathname === "/api/v1/workers/me" && UUID_RE.test(asked);
    headers.set("X-Worker-Id", lookup ? asked : wid);
    headers.set("X-Admin", "1");
  }

  const hasBody = req.method !== "GET" && req.method !== "HEAD";
  let upstream: Response;
  try {
    upstream = await fetch(target, {
      method: req.method,
      headers,
      body: hasBody ? await req.arrayBuffer() : undefined,
      cache: "no-store",
      redirect: "manual",
      signal: AbortSignal.timeout(30_000),
    });
  } catch {
    return Response.json(
      { error: { code: "UNAVAILABLE", message: "The Corpus API is not reachable." } },
      { status: 503, headers: { "Retry-After": "1" } },
    );
  }
  const out = new Headers();
  for (const h of PASS_RES) {
    const v = upstream.headers.get(h);
    if (v !== null) out.set(h, v);
  }
  const body = upstream.status === 204 || req.method === "HEAD" ? null : await upstream.arrayBuffer();
  return new Response(body, { status: upstream.status, headers: out });
}
