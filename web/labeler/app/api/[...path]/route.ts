/**
 * /api/* in the three build modes (next.config.ts):
 *  - demo  (CORPUS_API_URL unset): the in-memory fake API from lib/demo/fakeApi.ts (Vercel).
 *  - local (CORPUS_API_URL set + CORPUS_LOCAL_MODE=1, `make local`): proxied to the real API with the worker id
 *          taken from the signed sign-in cookie (lib/local/proxy.ts).
 *  - proxy (CORPUS_API_URL set): next.config.ts rewrites /api/* to the API (afterFiles rewrites run before
 *          dynamic routes, so the rewrite wins) and this handler 404s as a guard.
 */
import { handleDemoRequest } from "@/lib/demo/fakeApi";
import { proxyToCorpus } from "@/lib/local/proxy";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

async function handler(req: Request): Promise<Response> {
  if (process.env.CORPUS_API_URL) {
    if (process.env.CORPUS_LOCAL_MODE === "1") return proxyToCorpus(req);
    return Response.json({ detail: "Not Found" }, { status: 404 });
  }
  return handleDemoRequest(req);
}

export { handler as GET, handler as POST, handler as PUT, handler as PATCH, handler as DELETE, handler as HEAD, handler as OPTIONS };
