// CORPUS_API_URL: base URL of the Corpus API (no trailing slash). /api/* is proxied to it.
const api = (process.env.CORPUS_API_URL || "http://127.0.0.1:16800").replace(/\/+$/, "");

/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  async rewrites() {
    return [{ source: "/api/:path*", destination: `${api}/:path*` }];
  },
};
export default nextConfig;
