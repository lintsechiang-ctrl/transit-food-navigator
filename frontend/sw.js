const CACHE_NAME = "tw-transit-food-v74";
const SHELL_ASSETS = [
  "/",
  "/index.html",
  "/css/styles.css?v=74",
  "/js/theme-init.js",
  "/js/icons.js",
  "/js/api.js",
  "/js/app.js",
  "/js/map.js",
  "/js/mrt.js",
  "/js/bus.js",
  "/js/bus-plan-render.js",
  "/js/bus-route-detail.js",
  "/js/plan-format.js",
  "/js/transit-alerts.js",
  "/js/food.js",
  "/js/food-rank.js",
  "/js/food-personal.js",
  "/js/location.js",
  "/js/place-picker.js",
  "/js/alerts.js",
  "/js/push-check.js",
  "/js/new-shops.js",
  "/js/new-shops-group.js",
  "/js/nav-history.js",
  "/js/theme.js",
  "/js/sync.js",
  "/js/cost-watch.js",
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
  // Audio is left to the browser: Safari needs range requests, which cached copies cannot answer
  if (url.pathname.startsWith("/api/") || url.pathname.startsWith("/audio/") || url.origin !== self.location.origin) {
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
  const show = self.registration.showNotification(payload.title, {
    body: payload.body,
    icon: "/icon.svg",
    badge: "/icon.svg",
    tag: payload.tag || "twtf-alert",
    renotify: true,
    requireInteraction: Boolean(payload.urgent),
    silent: false,
    vibrate: [500, 150, 500, 150, 700, 200, 500, 150, 500],
    data: { alertId: payload.alert_id || "", ackToken: payload.ack_token || "" },
    actions: [{ action: "ack", title: "✅ 我知道了" }],
  });
  // Tells an open page that pushes really arrive on this device
  const tellPages = self.clients
    .matchAll({ type: "window", includeUncontrolled: true })
    .then((list) =>
      list.forEach((c) =>
        c.postMessage({
          type: "twtf-push-received",
          alertId: payload.alert_id || "",
          hidden: c.visibilityState !== "visible",
        })
      )
    );
  event.waitUntil(Promise.all([show, tellPages.catch(() => {})]));
});

/** The user has seen it: stop repeating the push, and stop the alarm on an open page. */
function acknowledge(notification) {
  const { alertId, ackToken } = notification.data || {};
  if (!alertId || !ackToken) return Promise.resolve();
  const pages = self.clients
    .matchAll({ type: "window", includeUncontrolled: true })
    .then((list) => list.forEach((c) => c.postMessage({ type: "twtf-alert-ack", alertId })));
  const server = fetch("/api/alerts/ack", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ alert_id: alertId, ack_token: ackToken }),
  });
  return Promise.all([pages.catch(() => {}), server.catch(() => {})]);
}

self.addEventListener("notificationclose", (event) => {
  event.waitUntil(acknowledge(event.notification));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(acknowledge(event.notification));
  if (event.action === "ack") return;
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
