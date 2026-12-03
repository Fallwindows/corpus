// CORPUS_API_URL: base URL of the Corpus API (no trailing slash).
//  - SET   -> proxy mode: /api/* is rewritten to it (rewrites are baked in at BUILD time, so set it for `next build`).
//  - UNSET -> demo mode (e.g. Vercel with no env vars): /api/* is served by the in-memory fake API in
//             src/app/api/[...path]/route.ts and the UI shows a "Demo data" banner.
//  - SET and CORPUS_LOCAL_MODE=1 -> local mode (`make local`, web/admin/Dockerfile): no rewrite; the route handler
//             proxies /api/* to the real API with X-Admin: 1 and X-Worker-Id from the signed sign-in cookie. The demo
//             sign-in and middleware gate stay on (NEXT_PUBLIC_DEMO_MODE=1); output is a standalone server.
const raw = (process.env.CORPUS_API_URL || "").trim();
const api = raw.replace(/\/+$/, "");
const local = !!api && process.env.CORPUS_LOCAL_MODE === "1";

/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  env: { NEXT_PUBLIC_DEMO_MODE: api && !local ? "" : "1", NEXT_PUBLIC_LOCAL_MODE: local ? "1" : "" },
  ...(local ? { output: "standalone" } : {}),
  async rewrites() {
    // afterFiles rewrites run before dynamic routes, so in proxy mode this wins over the demo handler.
    return api && !local ? [{ source: "/api/:path*", destination: `${api}/:path*` }] : [];
  },
};
export default nextConfig;
