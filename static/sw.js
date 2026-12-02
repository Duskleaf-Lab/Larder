/* Larder service worker: the app shell and anything saved to this device,
   available with no network. Registered only from a secure origin (the
   an https origin); plain LAN http never gets here.
   Caches: shell (page + static, keyed by versioned url), media (saved
   stream/thumb/subs, put there by the page when the user taps Save), data (last
   good copy of the small JSON endpoints + every thumb seen, so lists render). */
const SHELL = "shell-v2", MEDIA = "media-v1", DATA = "data-v1";

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil((async () => {
  const keep = new Set([SHELL, MEDIA, DATA]);
  for (const name of await caches.keys()) if (!keep.has(name)) await caches.delete(name);
  await self.clients.claim();
})()));

const MEDIA_RE = /^\/api\/jobs\/[^/]+\/(stream|thumb|subs)$/;
const DATA_PATHS = new Set(["/api/jobs", "/api/playlists", "/api/stats", "/api/prefs",
                            "/api/series", "/api/reco/offers", "/api/learn", "/manifest.json"]);

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  const u = new URL(req.url);
  if (u.origin !== self.location.origin) return;
  if (u.pathname === "/api/events" || u.pathname === "/sw.js") return;   // SSE: never buffer
  if (MEDIA_RE.test(u.pathname)) { e.respondWith(media(req, u)); return; }
  if (DATA_PATHS.has(u.pathname)) { e.respondWith(networkFirst(req, DATA)); return; }
  if (u.pathname === "/") { e.respondWith(networkFirst(req, SHELL)); return; }
  if (u.pathname.startsWith("/static/")) { e.respondWith(cacheFirst(req, SHELL)); return; }
});

async function media(req, u) {
  const key = u.origin + u.pathname;                 // the page saves under the bare path
  const cache = await caches.open(MEDIA);
  const hit = await cache.match(key);
  if (u.pathname.endsWith("/subs")) {                // tiny and can change language: fresh when online,
    try {                                            // and a saved copy is refreshed in place
      const res = await fetch(req);
      if (res.ok && hit) cache.put(key, res.clone());
      return res;
    } catch (_) {
      return hit || Response.error();
    }
  }
  if (hit) return rangeify(req, hit);
  if (u.pathname.endsWith("/thumb")) {               // thumbs are tiny: keep every one we see
    const data = await caches.open(DATA);
    try {
      const res = await fetch(req);
      if (res.ok) data.put(key, res.clone());
      return res;
    } catch (_) {
      return (await data.match(key)) || Response.error();
    }
  }
  try { return await fetch(req); } catch (_) { return Response.error(); }
}

/* <audio>/<video> ask for byte ranges; a cached full body has to be sliced
   or seeking (and on some builds playback itself) does not work offline. */
async function rangeify(req, res) {
  const range = req.headers.get("range");
  const blob = await res.blob();
  const total = blob.size;
  const type = res.headers.get("content-type") || "application/octet-stream";
  if (!range) {
    return new Response(blob, { status: 200, headers: {
      "Content-Type": type, "Content-Length": String(total), "Accept-Ranges": "bytes" } });
  }
  const m = /bytes=(\d*)-(\d*)/.exec(range);
  let start = m && m[1] ? parseInt(m[1], 10) : 0;
  let end = m && m[2] ? parseInt(m[2], 10) : total - 1;
  if (!Number.isFinite(start) || start >= total) {
    return new Response(null, { status: 416, headers: { "Content-Range": `bytes */${total}` } });
  }
  end = Math.min(end, total - 1);
  return new Response(blob.slice(start, end + 1), { status: 206, headers: {
    "Content-Type": type, "Content-Length": String(end - start + 1),
    "Content-Range": `bytes ${start}-${end}/${total}`, "Accept-Ranges": "bytes" } });
}

async function networkFirst(req, name) {
  const cache = await caches.open(name);
  try {
    const res = await fetch(req);
    if (res.ok) cache.put(req.url, res.clone());
    return res;
  } catch (_) {
    const hit = await cache.match(req.url);
    return hit || new Response(JSON.stringify({ offline: true }), {
      status: 503, headers: { "Content-Type": "application/json" } });
  }
}
async function cacheFirst(req, name) {
  const cache = await caches.open(name);
  const hit = await cache.match(req.url);
  if (hit) return hit;
  try {
    const res = await fetch(req);
    if (res.ok) cache.put(req.url, res.clone());
    return res;
  } catch (_) { return Response.error(); }
}
