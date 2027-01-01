// Keeps the app's screens (page, styles, scripts, font) on the device so it opens quickly and without a connection.
// Odds, scores and answers are never kept: every /api request goes to the server, so old prices cannot be mistaken for new ones.
// main.py fills in the build and the list of files.
const CACHE = "screens-__BUILD__";
const SHELL = __SHELL__;
const PAGE_WAIT_MS = 3000;

async function keep(cache, url) {
  const res = await fetch(url, { cache: "no-cache" });
  // While a new version is going live, the old server may still answer: do not mix the two.
  if (res.headers.get("x-build") !== "__BUILD__") throw new Error(`${url} is from another version`);
  // A signed-out device is sent to the sign-in page: never keep that in place of the app.
  if (!res.ok || res.redirected) throw new Error(`${url}: ${res.status}`);
  await cache.put(url, res);
}

self.addEventListener("install", (e) => {
  e.waitUntil(
    caches
      .open(CACHE)
      .then((c) => Promise.all(["/", ...SHELL].map((u) => keep(c, u))))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches
      .keys()
      .then((names) => Promise.all(names.filter((n) => n !== CACHE).map((n) => caches.delete(n))))
      .then(() => self.clients.claim())
  );
});

// The page itself: the newest from the server, or the kept one when the server is slow or out of reach.
async function page(request) {
  const kept = await (await caches.open(CACHE)).match("/");
  const fresh = fetch(request);
  if (!kept) return fresh;
  const usable = fresh.then((res) => (res.status >= 500 ? kept : res)).catch(() => kept);
  const slow = new Promise((resolve) => setTimeout(() => resolve(kept), PAGE_WAIT_MS));
  return Promise.race([usable, slow]);
}

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  if (e.request.mode === "navigate" && url.pathname === "/") {
    e.respondWith(page(e.request));
  } else if (url.pathname.startsWith("/static/")) {
    e.respondWith(caches.open(CACHE).then((c) => c.match(e.request)).then((hit) => hit || fetch(e.request)));
  }
});
