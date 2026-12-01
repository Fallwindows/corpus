import type { NextConfig } from "next";

/**
 * Two modes, chosen at BUILD time by CORPUS_API_URL (rewrites are compiled into the routes manifest):
 *  - CORPUS_API_URL set   -> /api/* is proxied to that Corpus API, so the browser never makes cross-origin
 *                            calls. (dev/run-e2e.sh sets it to the Python fake on 127.0.0.1:16810.)
 *  - CORPUS_API_URL unset -> DEMO MODE: no rewrite; app/api/[...path]/route.ts serves an in-memory fake
 *                            API (lib/demo/fakeApi.ts) so the site runs on Vercel with no backend.
 * afterFiles rewrites are checked before dynamic routes, so in proxy mode the rewrite wins; the route
 * handler additionally 404s when CORPUS_API_URL is set.
 */
const RAW_API = (process.env.CORPUS_API_URL || "").trim().replace(/\/+$/, "");
const DEMO = !RAW_API;

const config: NextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  // Inlined into the client bundle: drives the "Demo data" banner.
  env: { NEXT_PUBLIC_DEMO_MODE: DEMO ? "1" : "" },
  async rewrites() {
    return {
      // The public landing page (public/landing.html, from the Corpus Landing design) is the front page.
      beforeFiles: [{ source: "/", destination: "/landing.html" }],
      afterFiles: DEMO ? [] : [{ source: "/api/:path*", destination: `${RAW_API}/:path*` }],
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
