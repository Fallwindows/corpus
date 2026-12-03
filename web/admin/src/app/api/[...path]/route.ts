// /api/* in the three build modes (next.config.mjs):
//  - demo  (CORPUS_API_URL unset): the in-memory fake API from src/lib/demo/fakeApi.ts (Vercel).
//  - local (CORPUS_API_URL set + CORPUS_LOCAL_MODE=1, `make local`): proxied to the real API with X-Admin: 1 and
//          the admin's worker id from the signed sign-in cookie (src/lib/local/proxy.ts).
//  - proxy (CORPUS_API_URL set): next.config.mjs rewrites /api/* to the real API and this handler is never
//          reached; the guard below makes it return 404 even if it were.
import { handleDemoApi } from "@/lib/demo/fakeApi";
import { proxyToCorpus } from "@/lib/local/proxy";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

async function handle(req: Request, ctx: { params: Promise<{ path: string[] }> }): Promise<Response> {
  if (process.env.CORPUS_API_URL) {
    if (process.env.CORPUS_LOCAL_MODE === "1") return proxyToCorpus(req);
    return new Response(JSON.stringify({ detail: "Not Found" }), {
      status: 404,
      headers: { "content-type": "application/json" },
    });
  }
  const { path } = await ctx.params;
  return handleDemoApi(req, "/" + path.join("/"));
}

export { handle as GET, handle as POST, handle as PUT, handle as PATCH, handle as DELETE, handle as HEAD };
