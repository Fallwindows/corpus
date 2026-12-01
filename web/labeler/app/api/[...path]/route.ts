/**
 * Demo-mode Corpus API (no backend). Serves the TypeScript port of dev/fake_api.py from lib/demo/fakeApi.ts.
 *
 * Only active when CORPUS_API_URL is unset. When it is set, next.config.ts rewrites /api/* to the real
 * API (afterFiles rewrites run before dynamic routes, so the rewrite wins) and this handler 404s as a guard.
 */
import { handleDemoRequest } from "@/lib/demo/fakeApi";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

async function handler(req: Request): Promise<Response> {
  if (process.env.CORPUS_API_URL) {
    return Response.json({ detail: "Not Found" }, { status: 404 });
  }
  return handleDemoRequest(req);
}

export { handler as GET, handler as POST, handler as PUT, handler as PATCH, handler as DELETE, handler as HEAD, handler as OPTIONS };
