// Shows the last copy of the import page instantly (the tunnel can stall for
// seconds), then refreshes the cached copy in the background. The page itself
// re-fetches live status right away when it was served from this cache.
const CACHE = "import-shell-v6";
const PAGE = new URL("./", self.location).href;

self.addEventListener("install", e => {
  self.skipWaiting();
  e.waitUntil(caches.open(CACHE).then(c => c.add(PAGE)).catch(() => {}));  // so the very next visit is instant
});
self.addEventListener("activate", e => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (k !== CACHE) await caches.delete(k);
  await self.clients.claim();
})()));

self.addEventListener("fetch", e => {
  const req = e.request;
  if (req.method !== "GET" || req.mode !== "navigate" || req.url.split(/[?#]/)[0] !== PAGE) return;
  e.respondWith((async () => {
    const cache = await caches.open(CACHE);
    const cached = await cache.match(PAGE);
    const fresh = fetch(req).then(async res => {
      if (res.ok && res.headers.get("content-type")?.startsWith("text/html")) await cache.put(PAGE, res.clone());
      return res;
    });
    if (cached) { e.waitUntil(fresh.catch(() => {})); return cached; }
    return fresh;
  })());
});
