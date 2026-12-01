// CORPUS_API_URL: base URL of the Corpus API (no trailing slash).
//  - SET   -> proxy mode: /api/* is rewritten to it (rewrites are baked in at BUILD time, so set it for `next build`).
//  - UNSET -> demo mode (e.g. Vercel with no env vars): /api/* is served by the in-memory fake API in
//             src/app/api/[...path]/route.ts and the UI shows a "Demo data" banner.
const raw = (process.env.CORPUS_API_URL || "").trim();
const api = raw.replace(/\/+$/, "");

/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  env: { NEXT_PUBLIC_DEMO_MODE: api ? "" : "1" },
  async rewrites() {
    // afterFiles rewrites run before dynamic routes, so in proxy mode this wins over the demo handler.
    return api ? [{ source: "/api/:path*", destination: `${api}/:path*` }] : [];
  },
};
export default nextConfig;
