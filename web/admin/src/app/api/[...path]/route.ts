// Demo-mode API (no backend). See src/lib/demo/fakeApi.ts.
// In proxy mode (CORPUS_API_URL set) next.config.mjs rewrites /api/* to the real API and this handler is
// never reached; the guard below makes it return 404 even if it were.
import { handleDemoApi } from "@/lib/demo/fakeApi";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

async function handle(req: Request, ctx: { params: Promise<{ path: string[] }> }): Promise<Response> {
  if (process.env.CORPUS_API_URL) {
    return new Response(JSON.stringify({ detail: "Not Found" }), {
      status: 404,
      headers: { "content-type": "application/json" },
    });
  }
  const { path } = await ctx.params;
  return handleDemoApi(req, "/" + path.join("/"));
}

export { handle as GET, handle as POST, handle as PUT, handle as PATCH, handle as DELETE, handle as HEAD };
