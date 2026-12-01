import type { NextConfig } from "next";

/**
 * /api/* is proxied to the Corpus API so the browser never makes cross-origin API calls.
 * CORPUS_API_URL is read when the server starts (dev) / when `next build` runs (rewrites are
 * compiled into the routes manifest) — set it for both. Default: the dev fake API on 16810.
 */
const API = (process.env.CORPUS_API_URL || "http://127.0.0.1:16810").replace(/\/+$/, "");

const config: NextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${API}/:path*` }];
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
