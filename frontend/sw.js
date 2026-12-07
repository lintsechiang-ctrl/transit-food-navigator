const CACHE_NAME = "tw-transit-food-v58";
const SHELL_ASSETS = [
  "/",
  "/index.html",
  "/css/styles.css?v=58",
  "/js/theme-init.js",
  "/js/api.js",
  "/js/app.js",
  "/js/map.js",
  "/js/mrt.js",
  "/js/bus.js",
  "/js/plan-format.js",
  "/js/food.js",
  "/js/food-rank.js",
  "/js/food-personal.js",
  "/js/location.js",
  "/js/place-picker.js",
  "/js/alerts.js",
  "/js/new-shops.js",
  "/js/nav-history.js",
  "/js/theme.js",
  "/js/sync.js",
  "/manifest.json",
  "/icon.svg",
  "/vendor/leaflet/leaflet.css",
  "/vendor/leaflet/leaflet.js",
  "/vendor/leaflet/images/marker-icon.png",
  "/vendor/leaflet/images/marker-icon-2x.png",
  "/vendor/leaflet/images/marker-shadow.png",
  "/vendor/leaflet/images/layers.png",
  "/vendor/leaflet/images/layers-2x.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) => cache.addAll(SHELL_ASSETS.map((u) => new Request(u, { cache: "reload" }))))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") return;
  const url = new URL(event.request.url);
  if (url.pathname.startsWith("/api/") || url.origin !== self.location.origin) {
    return;
  }

  const isNavigation =
    event.request.mode === "navigate" || url.pathname === "/" || url.pathname === "/index.html";

  if (isNavigation) {
    event.respondWith(
      fetch(event.request)
        .then((resp) => {
          if (resp && resp.ok) {
            const clone = resp.clone();
            caches.open(CACHE_NAME).then((c) => c.put(event.request, clone));
          }
          return resp;
        })
        .catch(() => caches.match(event.request).then((m) => m || caches.match("/index.html")))
    );
    return;
  }

  // Stale-While-Revalidate for same-origin static assets (JS / CSS / vendor / icons)
  // Note: event.waitUntil MUST be called synchronously inside the fetch event handler.
  const netPromise = fetch(event.request)
    .then((resp) => {
      if (resp && resp.ok) {
        const clone = resp.clone();
        return caches
          .open(CACHE_NAME)
          .then((c) => c.put(event.request, clone))
          .then(() => resp);
      }
      return resp;
    })
    .catch(() => null);
  event.waitUntil(netPromise.catch(() => {}));
  event.respondWith(
    caches.match(event.request).then((cached) => cached || netPromise.then((r) => r || Response.error()))
  );
});

self.addEventListener("push", (event) => {
  let payload = { title: "台灣通公車提醒", body: "您的公車即將到站！", tag: "twtf-alert", urgent: true };
  if (event.data) {
    try {
      payload = { ...payload, ...event.data.json() };
    } catch {
      payload.body = event.data.text();
    }
  }
  event.waitUntil(
    self.registration.showNotification(payload.title, {
      body: payload.body,
      icon: "/icon.svg",
      badge: "/icon.svg",
      tag: payload.tag || "twtf-alert",
      renotify: true,
      requireInteraction: Boolean(payload.urgent),
      vibrate: [500, 150, 500, 150, 700, 200, 500, 150, 500],
      actions: [{ action: "ack", title: "✅ 我知道了" }],
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clientList) => {
      for (const client of clientList) {
        if ("focus" in client) return client.focus();
      }
      if (self.clients.openWindow) return self.clients.openWindow("/");
      return null;
    })
  );
});
