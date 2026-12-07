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

test("plan-format labels city metro legs and folds city bus stops", async () => {
  const pf = await import("../frontend/js/plan-format.js");
  assert.equal(pf.metroStationLabel({ name: "美麗島", system: "KRTC" }), "捷運美麗島站");
  assert.equal(pf.metroStationLabel({ name: "環北站", system: "TYMC" }), "機捷環北站");
  assert.equal(pf.metroStationLabel({ name: "駁二蓬萊", system: "KLRT" }), "輕軌駁二蓬萊站");
  assert.equal(pf.metroLegTitle({ segments: [{ line: "KL_C" }] }), "🚈 輕軌");
  assert.equal(pf.metroLegTitle({ segments: [{ line: "KR_O" }, { line: "KL_C" }] }), "🚇 捷運＋輕軌");
  assert.equal(pf.metroLegTitle({ segments: [{ line: "BL" }] }), "🚇 捷運");
  const html = pf.viaStopsHtml({ nationwide: true, stops_count: 2, via_stops: ["甲", "<乙>", "丙"] });
  assert.match(html, /經過 2 站/);
  assert.match(html, /&lt;乙&gt;/);
  assert.equal(pf.viaStopsHtml({ nationwide: false, via_stops: ["甲", "乙"] }), "");
});

// ---- food-rank: opening hours, price and mode rules (pure functions) ----
const MON = 1 * 1440; // Monday 00:00 as minute of week

test("openInfo: open, closing soon, closed with next opening, past midnight and 24h", () => {
  const lunch = { hours: { spans: [[MON + 11 * 60, MON + 14 * 60]] } };
  assert.equal(rank.openInfo(lunch, MON + 12 * 60).state, "open");
  assert.match(rank.openInfo(lunch, MON + 12 * 60).label, /14:00 打烊/);
  assert.equal(rank.openInfo(lunch, MON + 13 * 60 + 30).state, "closing_soon");
  const closed = rank.openInfo(lunch, MON + 15 * 60);
  assert.equal(closed.state, "closed");
  assert.match(closed.label, /週一 11:00 開門|下週|11:00 開門/);
  // Google splits a late-night shop into Mon 18:00–24:00 + Tue 00:00–02:00: one span ending 02:00
  const night = { hours: { spans: [[MON + 18 * 60, MON + 1440], [MON + 1440, MON + 1440 + 120]] } };
  const late = rank.openInfo(night, MON + 23 * 60);
  assert.equal(late.state, "open");
  assert.equal(late.minsLeft, 180);
  assert.equal(rank.openInfo({ hours: { always_open: true, spans: [] } }, 0).label, "24 小時營業");
  assert.equal(rank.openInfo({ business_status: "CLOSED_TEMPORARILY" }, 0).label, "暫停營業");
  assert.equal(rank.openInfo({ open_now: true }, 0).state, "open");
  assert.equal(rank.openInfo({}, 0).state, "unknown");
});

test("effectiveHours prefers dated holiday hours only while they are valid", () => {
  const now = Date.UTC(2026, 11, 7, 4, 0); // 2026-12-07 12:00 Taipei
  const hours = {
    spans: [[MON, MON + 60]],
    current: { spans: [[0, 10]], valid_until: now / 1000 + 3600, special_dates: ["2026-12-07"] },
  };
  const eff = rank.effectiveHours(hours, now);
  assert.deepEqual(eff.spans, [[0, 10]]);
  assert.equal(eff.special, true);
  assert.deepEqual(rank.effectiveHours(hours, now + 2 * 3600 * 1000).spans, [[MON, MON + 60]]);
  assert.equal(rank.effectiveHours({ spans: [] }), null);
});

test("pricePerPerson uses range, then level, then the AI note", () => {
  assert.equal(rank.pricePerPerson({ price_from: 200, price_to: 400 }), 300);
  assert.equal(rank.pricePerPerson({ price_level: 2 }), 350);
  assert.equal(rank.pricePerPerson({ dish_note: { price_from: 100, price_to: 200 } }), 150);
  assert.equal(rank.pricePerPerson({}), null);
});

test("mode rules: basic-info shops say no rating instead of a low rating", () => {
  const info = { state: "open", minsLeft: 300 };
  assert.deepEqual(rank.mismatchReasons({ basic_info: true }, "gathering", info).slice(0, 1), ["沒有評分資料"]);
  assert.deepEqual(rank.mismatchReasons({ rating: 3.9, review_count: 500 }, "gathering", info).slice(0, 1), ["評分未達 4.2"]);
  assert.ok(rank.mismatchReasons({ price_from: 400, price_to: 600 }, "cheap", info).includes("價位偏高"));
  assert.equal(rank.suggestModeForTime(MON + 22 * 60), "late_night");
  assert.equal(rank.suggestModeForTime(MON + 12 * 60), "all");
});

test("closure reasons and name matching ignore width and spacing", () => {
  assert.equal(rank.closureReason({ closure_flag: { source: "google" } }), rank.GOOGLE_CLOSED_REASON);
  assert.equal(rank.closureReason({ closure_flag: { level: "moved" } }), "可能已搬遷");
  assert.equal(rank.closureReason({}), null);
  assert.ok(rank.matchesKeywords("ＭＯＳ Burger 摩斯", ["mos burger"]));
  assert.ok(!rank.matchesKeywords("麥味登", ["麥當勞"]));
  assert.equal(rank.walkMetres({ distance_m: 400 }), 500);
  assert.equal(rank.walkMetres({ walk_m: 620, distance_m: 400 }), 620);
});

test("taipeiMinuteOfWeek uses Taiwan time", () => {
  // 2026-12-07 is a Monday; 03:30 UTC = 11:30 Taipei
  assert.equal(rank.taipeiMinuteOfWeek(new Date(Date.UTC(2026, 11, 7, 3, 30))), MON + 11 * 60 + 30);
  assert.equal(rank.taipeiDate(new Date(Date.UTC(2026, 11, 6, 17, 0))), "2026-12-07");
});
