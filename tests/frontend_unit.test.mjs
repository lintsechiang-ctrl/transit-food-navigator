import test from "node:test";
import assert from "node:assert/strict";

// Provide minimal browser globals before importing api.js / sync.js
const memStore = new Map();
globalThis.localStorage = {
  getItem: (k) => (memStore.has(k) ? memStore.get(k) : null),
  setItem: (k, v) => memStore.set(k, String(v)),
  removeItem: (k) => memStore.delete(k),
  clear: () => memStore.clear(),
};
globalThis.window = { location: { origin: "https://example.test", search: "" } };
globalThis.document = { querySelector: () => null, getElementById: () => null };

const api = await import("../frontend/js/api.js");
const rank = await import("../frontend/js/food-rank.js");
const sync = await import("../frontend/js/sync.js");

test("safeHttpUrl blocks unsafe and scheme-less URLs", () => {
  assert.equal(api.safeHttpUrl("https://maps.google.com/?q=1"), "https://maps.google.com/?q=1");
  assert.equal(api.safeHttpUrl("http://example.com/shop"), "http://example.com/shop");
  assert.equal(api.safeHttpUrl("javascript:alert(1)"), "https://www.google.com/maps");
  assert.equal(api.safeHttpUrl("data:text/html,<script>"), "https://www.google.com/maps");
  assert.equal(api.safeHttpUrl("/local/path"), "https://www.google.com/maps");
  assert.equal(api.safeHttpUrl("relative.html"), "https://www.google.com/maps");
});

test("safeHexColor validates 3/6 digit hex colors only", () => {
  assert.equal(api.safeHexColor("#0f766e"), "#0f766e");
  assert.equal(api.safeHexColor("#ABC"), "#ABC");
  assert.equal(api.safeHexColor("red;background:url(x)"), "#0f766e");
  assert.equal(api.safeHexColor("#12345"), "#0f766e");
  assert.equal(api.safeHexColor(null), "#0f766e");
});

test("escapeHtml escapes HTML meta characters", () => {
  assert.equal(api.escapeHtml(`<script>alert("a'&b")</script>`), "&lt;script&gt;alert(&quot;a&#39;&amp;b&quot;)&lt;/script&gt;");
});

test("food-rank parseOsmHours and rankPlaces categorize correctly", () => {
  const parsed = rank.parseOsmHours("Mo-Su 11:00-21:00");
  assert.equal(parsed.always_open, false);
  assert.equal(parsed.spans.length, 7);

  // Monday 12:00 Taipei minute of week = 1 * 1440 + 720 = 2160
  const mow = 2160;
  const openShop = { place_id: "p1", name: "小麵館", rating: 4.3, review_count: 120, walk_min: 5, open_now: true, price_level: 1 };
  const avoidShop = { place_id: "p2", name: "踩雷店", rating: 4.5, review_count: 200, walk_min: 4, open_now: true, price_level: 1 };
  const hiddenShop = { place_id: "p3", name: "某連鎖店", rating: 4.2, review_count: 80, walk_min: 3, open_now: true, price_level: 1 };

  const { matched, others } = rank.rankPlaces([openShop, avoidShop, hiddenShop], "cheap", mow, {
    personal: {
      favorites: new Set(["p1"]),
      eatenDays: new Map(),
      notes: { p2: { avoid: true, text: "太鹹" } },
    },
    extraHidden: ["某連鎖"],
  });

  assert.equal(matched.length, 1);
  assert.equal(matched[0].place.place_id, "p1");
  assert.equal(others.length, 2);
});

test("sync diffItems and fromServer handle additions, deletions, and firstSync", () => {
  const spec = sync.SYNC_SPEC.twtf_fav_routes;
  const cur = sync.toItems(spec, JSON.stringify([{ route_key: "TPE:307", name: "307" }]));
  const shadow = sync.toItems(spec, JSON.stringify([{ route_key: "TPE:307", name: "307" }, { route_key: "TPE:262", name: "262" }]));

  const diffNormal = sync.diffItems(cur, shadow, 5000, false);
  assert.equal(diffNormal["TPE:262"].v, null);
  assert.equal(diffNormal["TPE:307"], undefined);

  const diffFirst = sync.diffItems(cur, shadow, 5000, true);
  assert.equal(diffFirst["TPE:262"], undefined);

  const merged = sync.fromServer(spec, {
    "TPE:307": { t: 100, v: { route_key: "TPE:307", name: "307" } },
    "TPE:262": { t: 200, v: { route_key: "TPE:262", name: "262" } },
  });
  assert.deepEqual(
    JSON.parse(merged).map((r) => r.route_key),
    ["TPE:262", "TPE:307"]
  );
});

test("food.js uses NLSC {z}/{y}/{x} tile coordinates", async () => {
  const { readFileSync } = await import("node:fs");
  const foodSrc = readFileSync(new URL("../frontend/js/food.js", import.meta.url), "utf8");
  assert.ok(foodSrc.includes("wmts.nlsc.gov.tw/wmts/EMAP/default/GoogleMapsCompatible/{z}/{y}/{x}"));
  assert.equal(foodSrc.includes("GoogleMapsCompatible/{z}/{x}/{y}"), false);
});

test("apiFetch does not trigger PIN modal on generic 429 rate limits", async () => {
  let pinEvents = 0;
  globalThis.window.dispatchEvent = (ev) => {
    if (ev?.type === "twtf:pin-required") pinEvents += 1;
  };
  globalThis.CustomEvent = class {
    constructor(type, init) {
      this.type = type;
      this.detail = init?.detail;
    }
  };
  const origFetch = globalThis.fetch;
  try {
    api.state.pinPending = false;
    globalThis.fetch = async () => ({
      ok: false,
      status: 429,
      json: async () => ({ ok: false, error: "查詢過於頻繁" }),
    });
    await assert.rejects(() => api.apiFetch("/api/bus/route/search?q=307"), /查詢過於頻繁/);
    assert.equal(api.state.pinPending, false);
    assert.equal(pinEvents, 0);

    globalThis.fetch = async () => ({
      ok: false,
      status: 429,
      json: async () => ({ ok: false, code: "PIN_LOCKED", error: "密碼錯誤次數過多" }),
    });
    await assert.rejects(() => api.apiFetch("/api/bus/route/search?q=307"), /密碼錯誤次數過多/);
    assert.equal(api.state.pinPending, true);
    assert.equal(pinEvents, 1);
  } finally {
    api.state.pinPending = false;
    globalThis.fetch = origFetch;
  }
});

test("sw.js calls event.waitUntil synchronously inside fetch handler", async () => {
  const { readFileSync } = await import("node:fs");
  const swSrc = readFileSync(new URL("../frontend/sw.js", import.meta.url), "utf8");
  const listeners = {};
  const fakeSelf = {
    location: { origin: "https://example.test" },
    addEventListener: (type, fn) => {
      listeners[type] = fn;
    },
  };
  const fakeCaches = {
    match: async () => ({ ok: true, status: 200, fromCache: true }),
    open: async () => ({ put: async () => {} }),
  };
  const fakeFetch = async () => ({ ok: true, status: 200, clone: () => ({ ok: true }) });
  const fn = new Function("self", "caches", "fetch", "Response", "Request", swSrc);
  fn(fakeSelf, fakeCaches, fakeFetch, { error: () => ({ ok: false }) }, function (u) {
    return u;
  });

  let dispatchDone = false;
  let waitUntilSync = false;
  let responded = null;
  const ev = {
    request: { method: "GET", mode: "no-cors", url: "https://example.test/js/app.js" },
    waitUntil(p) {
      if (dispatchDone) throw new Error("InvalidStateError: waitUntil called after event finished");
      waitUntilSync = true;
      return p;
    },
    respondWith(p) {
      responded = p;
    },
  };
  listeners.fetch(ev);
  dispatchDone = true;
  assert.equal(waitUntilSync, true);
  const res = await responded;
  assert.equal(res.fromCache, true);
});
