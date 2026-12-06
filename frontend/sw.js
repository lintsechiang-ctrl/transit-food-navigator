const CACHE_NAME = "tw-transit-food-v45";
const SHELL_ASSETS = [
  "/",
  "/index.html",
  "/css/styles.css?v=45",
  "/js/api.js",
  "/js/alerts.js",
  "/js/map.js",
  "/js/bus.js",
  "/js/mrt.js",
  "/js/food.js",
  "/js/food-rank.js",
  "/js/new-shops.js",
  "/js/location.js",
  "/js/food-personal.js",
  "/js/theme.js",
  "/js/nav-history.js",
  "/js/place-picker.js",
  "/js/sync.js",
  "/js/app.js",
  "/manifest.json",
  "/icon.svg"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(SHELL_ASSETS)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (url.pathname.startsWith("/api/") || url.origin !== self.location.origin) {
    return;
  }
  event.respondWith(
    fetch(event.request)
      .then((resp) => {
        if (resp && resp.ok && event.request.method === "GET") {
          const clone = resp.clone();
          caches.open(CACHE_NAME).then((c) => c.put(event.request, clone));
        }
        return resp;
      })
      .catch(() => caches.match(event.request))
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
