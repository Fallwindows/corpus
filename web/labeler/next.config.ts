import type { NextConfig } from "next";

/**
 * Two modes, chosen at BUILD time by CORPUS_API_URL (rewrites are compiled into the routes manifest):
 *  - CORPUS_API_URL set   -> /api/* is proxied to that Corpus API, so the browser never makes cross-origin
 *                            calls. (dev/run-e2e.sh sets it to the Python fake on 127.0.0.1:16810.)
 *  - CORPUS_API_URL unset -> DEMO MODE: no rewrite; app/api/[...path]/route.ts serves an in-memory fake
 *                            API (lib/demo/fakeApi.ts) so the site runs on Vercel with no backend.
 *  - CORPUS_API_URL set AND CORPUS_LOCAL_MODE=1 -> LOCAL MODE (`make local`, web/labeler/Dockerfile): no rewrite;
 *                            app/api/[...path]/route.ts proxies /api/* to the real API and sets X-Worker-Id from
 *                            the signed sign-in cookie. The demo sign-in screen and middleware gate stay on
 *                            (NEXT_PUBLIC_DEMO_MODE=1), and the output is a standalone server for the container.
 * afterFiles rewrites are checked before dynamic routes, so in proxy mode the rewrite wins; the route
 * handler additionally 404s when CORPUS_API_URL is set (outside local mode).
 */
const RAW_API = (process.env.CORPUS_API_URL || "").trim().replace(/\/+$/, "");
const LOCAL = !!RAW_API && process.env.CORPUS_LOCAL_MODE === "1";
const DEMO = !RAW_API;

const config: NextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  // Inlined into the client bundle: drives the "Demo data" banner and the demo sign-in gate (also on in local mode).
  env: { NEXT_PUBLIC_DEMO_MODE: DEMO || LOCAL ? "1" : "", NEXT_PUBLIC_LOCAL_MODE: LOCAL ? "1" : "" },
  ...(LOCAL ? { output: "standalone" as const } : {}),
  async rewrites() {
    return {
      // The public landing page (public/landing.html, from the Corpus Landing design) is the front page.
      beforeFiles: [{ source: "/", destination: "/landing.html" }],
      afterFiles: DEMO || LOCAL ? [] : [{ source: "/api/:path*", destination: `${RAW_API}/:path*` }],
      fallback: [],
    };
  },
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "X-Frame-Options", value: "DENY" },
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "Referrer-Policy", value: "no-referrer" },
          { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
        ],
      },
      { source: "/sw.js", headers: [{ key: "Cache-Control", value: "no-cache" }] },
    ];
  },
};

export default config;
