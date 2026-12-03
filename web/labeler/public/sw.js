/* Corpus labeler service worker: offline app shell only.
 * - never touches /api/* (API calls, incl. the IndexedDB outbox retries, always go to the network)
 * - never caches media (cross-origin signed URLs; sensitive data must not persist on the device)
 * - /_next/static/* is content-hashed: cache-first
 * - navigations: network-first, falling back to the cached page so the app opens offline
 */
const VERSION = "corpus-shell-v3";
const SHELL = ["/", "/home", "/signin", "/label", "/review", "/work", "/calls", "/onboarding", "/manifest.webmanifest", "/icon.svg", "/icon-192.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(VERSION).then((c) => Promise.all(SHELL.map((u) => c.add(u).catch(() => undefined)))).then(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== VERSION).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

// The page sends the /_next/static URLs it already loaded (before this worker controlled it).
self.addEventListener("message", (event) => {
  const d = event.data;
  if (!d || d.type !== "precache" || !Array.isArray(d.urls)) return;
  const own = self.location.origin + "/_next/static/";
  const urls = d.urls.filter((u) => typeof u === "string" && u.startsWith(own)).slice(0, 200);
  event.waitUntil(caches.open(VERSION).then((c) => Promise.all(urls.map((u) => c.match(u).then((hit) => hit || c.add(u).catch(() => undefined))))));
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return; // media and anything cross-origin: untouched
  if (url.pathname.startsWith("/api/")) return;

  if (url.pathname.startsWith("/_next/static/")) {
    event.respondWith(
      caches.match(req).then((hit) => hit || fetch(req).then((res) => {
        if (res.ok) { const copy = res.clone(); caches.open(VERSION).then((c) => c.put(req, copy)); }
        return res;
      })),
    );
    return;
  }

  if (req.mode === "navigate") {
    event.respondWith(
      fetch(req).then((res) => {
        if (res.ok) { const copy = res.clone(); caches.open(VERSION).then((c) => c.put(url.pathname, copy)); }
        return res;
      }).catch(() => caches.match(url.pathname).then((hit) => hit || caches.match("/home")).then((hit) => hit || Response.error())),
    );
  }
});
