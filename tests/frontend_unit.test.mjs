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
const cost = await import("../frontend/js/cost-watch.js");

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

test("automatic refresh keeps plans in place and adds new ones last", async () => {
  const { keepPlanOrder } = await import("../frontend/js/plan-format.js");
  const ids = (list) => list.map((p) => p.id);
  const fresh = ["c", "new", "a", "b"].map((id) => ({ id }));
  assert.deepEqual(ids(keepPlanOrder(fresh, ["a", "b", "gone", "c"])), ["a", "b", "c", "new"]);
  assert.deepEqual(ids(keepPlanOrder(fresh, [])), ["c", "new", "a", "b"]);
});

test("shops marked closed disappear, also under another source's key", () => {
  const google = { place_id: "g1", name: "老王 麵店", lat: 25.04, lon: 121.5, walk_min: 3 };
  const osm = { place_id: null, name: "老王麵店", lat: 25.0403, lon: 121.5, walk_min: 3 };
  const branch = { place_id: "g2", name: "老王麵店", lat: 25.05, lon: 121.5, walk_min: 3 };
  const notes = { g1: { closed: true, name: "老王 麵店", lat: 25.04, lon: 121.5 } };
  const res = rank.rankPlaces([google, osm, branch], "all", 2160, { personal: { notes }, keyOf: (p) => p.place_id || p.name });
  assert.deepEqual([...res.matched, ...res.others].map((r) => r.place.place_id), ["g2"]);
  assert.equal(res.markedClosed, 2);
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

test("cost watch: trial countdown and alerts", () => {
  const now = new Date("2026-12-07T20:00:00+08:00");
  assert.equal(cost.daysUntil("2026-12-21", now), 14);
  assert.equal(cost.daysUntil("2026-12-06", now), -1);
  assert.equal(cost.daysUntil("12/21", now), null);
  const ok = { status: "ok", currency: "TWD", services: { rows: [], beyond_free: 0, trial_used: 0, owed: 0, currency: "TWD" } };
  assert.match(cost.cloudCostHtml(ok), /都在免費額度內/);
  assert.match(cost.cloudCostHtml(ok), /FREE_TRIAL_ENDS/);
  const past = {
    ...ok,
    services: {
      rows: [{ service: "Cloud Run", beyond_free: 0.0238, trial: 0.0239, owed: 0, free_tier: 3.2 }],
      beyond_free: 0.0238, trial_used: 0.0239, owed: 0, currency: "TWD", beyond_alert: true,
    },
  };
  const html = cost.cloudCostHtml(past);
  assert.match(html, /由試用金支付/);
  assert.match(html, /Cloud Run/);
  assert.match(html, / open>/);
  assert.equal(cost.cloudCostHtml({ status: "waiting" }), "");
});

test("apiFetch moves to the remembered peer when this site's backend is gone", async () => {
  const origFetch = globalThis.fetch;
  try {
    api.rememberPeerApiUrl("https://example.test/");
    assert.equal(api.state.peerApiUrl, "", "this site itself is never its own peer");
    api.rememberPeerApiUrl("https://home-pc.example.ts.net/");
    assert.equal(api.state.peerApiUrl, "https://home-pc.example.ts.net");
    const calls = [];
    globalThis.fetch = async (url) => {
      calls.push(String(url));
      if (!String(url).startsWith("https://")) {
        // Hosting answers with an HTML error page: not JSON
        return { ok: false, status: 404, json: async () => { throw new Error("not json"); } };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true, from: "peer" }) };
    };
    const data = await api.apiFetch("/api/bus/route/search?q=307");
    assert.equal(data.from, "peer");
    assert.equal(api.state.activeBackend, "peer");
    assert.deepEqual(calls, ["/api/bus/route/search?q=307", "https://home-pc.example.ts.net/api/bus/route/search?q=307"]);
    // The dead site is skipped for a while
    calls.length = 0;
    await api.apiFetch("/api/bus/route/search?q=307");
    assert.deepEqual(calls, ["https://home-pc.example.ts.net/api/bus/route/search?q=307"]);
  } finally {
    globalThis.fetch = origFetch;
    api.state.peerApiUrl = "";
    api.state.originDownUntil = 0;
    api.state.activeBackend = "same_origin";
    localStorage.removeItem("twtf_peer_api");
  }
});

test("shops another free map can't find sink to 'others' with a reason", () => {
  const mow = 3 * 1440 + 12 * 60;
  const places = [
    { name: "【測試資料】還在的店", distance_m: 200 },
    { name: "【測試資料】可能倒了", distance_m: 100, maybe_closed: "missing" },
    { name: "【測試資料】標示歇業", distance_m: 150, maybe_closed: "closed" },
  ];
  const { matched, others } = rank.rankPlaces(places, "all", mow, { hasGoogleData: false });
  assert.deepEqual(matched.map((r) => r.place.name), ["【測試資料】還在的店"]);
  assert.deepEqual(others.map((r) => r.reasons[0]), ["其他免費地圖找不到，可能已歇業", "其他免費地圖標示已歇業"]);
});

const newShopsGroup = await import("../frontend/js/new-shops-group.js");

test("groupShopsByArea splits shops per watch area and keeps original indexes", () => {
  const areas = [
    { id: "a", name: "【測試資料】甲區" },
    { id: "b", name: "【測試資料】乙區" },
    { id: "c", name: "【測試資料】丙區" },
  ];
  const shops = [
    { name: "【測試資料】店1", area_id: "b", first_seen: 300 },
    { name: "【測試資料】店2", area_id: "a", first_seen: 200 },
    { name: "【測試資料】店3", area_id: "b", first_seen: 100 },
    { name: "【測試資料】店4", area_id: "gone", first_seen: 50 },
  ];
  const groups = newShopsGroup.groupShopsByArea(areas, shops, 150);
  assert.deepEqual(groups.map((g) => g.id), ["a", "b", "c", "_other"]);
  assert.deepEqual(groups[1].shops.map((x) => x.idx), [0, 2]);
  assert.equal(groups[1].unread, 1);
  assert.equal(groups[0].unread, 1);
  assert.equal(groups[2].shops.length, 0);
  assert.equal(groups[3].name, "其他");
  assert.equal(newShopsGroup.validAreaFilter("b", groups), "b");
  assert.equal(newShopsGroup.validAreaFilter("removed", groups), "all");
  assert.equal(newShopsGroup.validAreaFilter(null, groups), "all");
});

test("scheduled buses keep their timetable label, also after a transfer", async () => {
  const { legEta } = await import("../frontend/js/plan-format.js");
  const eta = { seconds: 1800, status: "timetable", label: "14:35 班表" };
  assert.equal(legEta({ eta }, { reach_min: 12 }, true).label, eta.label);
});

test("disruption notices: only the systems in the plans, escaped", async () => {
  const { planSystems, transitAlertsHtml } = await import("../frontend/js/transit-alerts.js");
  const plans = [{ legs: [{ type: "walk" }, { type: "mrt", segments: [{ system: "NTDLRT" }, { system: "TRTC" }] }, { type: "intercity_rail", mode: "TRA" }] }];
  assert.deepEqual(planSystems(plans), ["NTDLRT", "TRA", "TRTC"]);
  assert.match(transitAlertsHtml([{ system_name: "台鐵", title: "<b>" }]), /&lt;b&gt;/);
  assert.equal(transitAlertsHtml([]), "");
});

test("right side of the road: checked by the next stop, wrong side only when it differs", async () => {
  const { sideCheckHtml } = await import("../frontend/js/plan-format.js");
  assert.match(sideCheckHtml("乙", "甲"), /站錯邊/);
  assert.doesNotMatch(sideCheckHtml("乙", "乙"), /站錯邊/);
  assert.match(sideCheckHtml("<b>", ""), /&lt;b&gt;/);
  assert.match(sideCheckHtml("乙", "", "923"), /923 的下一站/);
  assert.equal(sideCheckHtml("", "甲"), "");
});

const pushCheck = await import("../frontend/js/push-check.js");

/** Fake device: `states` = what the server answers for each test push. */
function fakePushDevice({ permission = "granted", usedKey = "AQID", states = ["ok"], arrives = true } = {}) {
  const log = { subscribed: 0, unsubscribed: 0 };
  let onMessage = null;
  const makeSub = (key, n) => ({
    endpoint: `https://push.test/${n}`,
    options: { applicationServerKey: pushCheck.urlBase64ToUint8Array(key).buffer },
    toJSON: () => ({ endpoint: `https://push.test/${n}` }),
    unsubscribe: async () => {
      log.unsubscribed += 1;
      current = null;
    },
  });
  let current = usedKey ? makeSub(usedKey, 0) : null;
  const pushManager = {
    getSubscription: async () => current,
    subscribe: async () => (current = makeSub("AQID", ++log.subscribed)),
  };
  Object.assign(window, { Notification: 1, PushManager: 1 });
  globalThis.Notification = { permission, requestPermission: async () => permission };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: {
      userAgent: "Android",
      serviceWorker: { ready: Promise.resolve({ pushManager }), addEventListener: (_t, fn) => (onMessage = fn) },
    },
  });
  pushCheck.initPushCheck();
  globalThis.fetch = async (url, opts) => {
    let data = { ok: true, public_key: "AQID" };
    if (String(url).includes("test-push")) {
      data = { ok: true, push_state: states.shift() };
      const alertId = JSON.parse(opts.body).test_id;
      if (data.push_state === "ok" && arrives) onMessage({ data: { type: "twtf-push-received", alertId } });
    }
    return { ok: true, status: 200, json: async () => data };
  };
  return log;
}

test("push check: passes on a healthy device without registering again", async () => {
  const log = fakePushDevice();
  const steps = {};
  const res = await pushCheck.runPushCheck((id, s) => (steps[id] = s));
  assert.equal(res.ok, true);
  assert.equal(res.renewed, false);
  assert.deepEqual(steps, { support: "ok", permission: "ok", register: "ok", send: "ok", receive: "ok" });
  assert.deepEqual(log, { subscribed: 0, unsubscribed: 0 });
});

test("push check: registers again when the key differs or the push service rejects it", async () => {
  let log = fakePushDevice({ usedKey: "BAUG" });
  assert.equal((await pushCheck.runPushCheck(() => {})).renewed, true);
  assert.deepEqual(log, { subscribed: 1, unsubscribed: 1 });
  log = fakePushDevice({ states: ["rejected", "ok"] });
  assert.equal((await pushCheck.runPushCheck(() => {})).renewed, true);
  assert.deepEqual(log, { subscribed: 1, unsubscribed: 1 });
  log = fakePushDevice({ states: ["gone", "gone"] });
  assert.equal((await pushCheck.runPushCheck(() => {})).problem, "send");
  assert.equal(log.subscribed, 1);
});

test("push check: names the blocked permission step", async () => {
  fakePushDevice({ permission: "denied" });
  const steps = {};
  const res = await pushCheck.runPushCheck((id, s, note) => (steps[id] = [s, note]));
  assert.equal(res.problem, "denied");
  assert.equal(steps.permission[0], "bad");
  assert.match(steps.permission[1], /允許/);
  assert.equal(steps.register, undefined);
});
