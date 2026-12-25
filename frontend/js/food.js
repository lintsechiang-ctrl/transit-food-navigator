/** Nearby food discovery, Google existence check, latest reviews, and AI dish/price analysis */

import { apiFetch, buildWalkNavUrl, escapeHtml, safeHttpUrl, showToast, state } from "./api.js";
import {
  CLOSURE_REASON,
  FOOD_MODES,
  AVOID_REASON,
  GOOGLE_CLOSED_REASON,
  effectiveHours,
  openInfo,
  parseOsmHours,
  rankPlaces,
  suggestModeForTime,
  taipeiMinuteOfWeek,
} from "./food-rank.js";
import {
  daysSince,
  getEatenHistory,
  getFavorites,
  getPlaceNote,
  lastEatenAt,
  markEaten,
  personalContext,
  placeKey,
  setPlaceNote,
  setMarkedClosed,
  getMarkedClosed,
  unmarkClosed,
  toggleFavorite,
  unmarkEaten,
} from "./food-personal.js";
import { distanceFromLabel, getFreshLocation, locationIsDefault, locationStatusText, pickLocationButtonHtml } from "./location.js";
import { getSignedInUser } from "./sync.js";

const MODE_STORAGE_KEY = "twtf_food_mode_choice";
// Search range is chosen as walking time. Real walks are never shorter than the straight
// line, so searching a straight-line circle of minutes x ~85 m (walking pace) is
// guaranteed to contain every place you can actually walk to in that time.
const MODE_WALK_MIN = { cheap: 10, gathering: 15, late_night: 10 };
const WALK_LIMITS = [5, 10, 15];
const SEARCH_M_PER_WALK_MIN = 85;
const MANUAL_MODE_TTL_MS = 4 * 3600 * 1000; // a hand-picked mode wins for 4 hours, then time of day decides

/** { mode, auto }: the user's recent manual pick, otherwise what fits the time of day. */
function loadInitialMode() {
  try {
    const saved = JSON.parse(localStorage.getItem(MODE_STORAGE_KEY) || "null");
    if (saved && FOOD_MODES.some((m) => m.id === saved.mode) && Date.now() - saved.at < MANUAL_MODE_TTL_MS) {
      return { mode: saved.mode, auto: false };
    }
  } catch {
    /* fall through to time-of-day */
  }
  return { mode: suggestModeForTime(taipeiMinuteOfWeek()), auto: true };
}

const CATEGORIES = [
  { id: "all", label: "全部美食" },
  { id: "noodles_local", label: "小吃麵飯" },
  { id: "cafe_brunch", label: "咖啡早午餐" },
  { id: "hotpot_bbq", label: "火鍋燒肉日韓" },
  { id: "snack_dessert", label: "甜點飲料" },
];

let currentAnchor = { type: "gps", label: "📍 目前位置", lat: null, lon: null };
let currentCategory = "all";
const initialMode = loadInitialMode();
let currentMode = initialMode.mode;
let modeIsAuto = initialMode.auto;
let currentWalkMin = MODE_WALK_MIN[currentMode] || 10;
const searchRadiusM = () => currentWalkMin * SEARCH_M_PER_WALK_MIN;
let walkMinPicked = false; // the user chose a walking range by hand: modes no longer change it
// What the server answer depends on: the gathering mode asks Google for extra (group) fields,
// the other modes share the same data and only re-rank it in the browser.
const dataTier = (mode) => (mode === "gathering" ? "group" : "base");
function searchSignature() {
  const kw = document.getElementById("food-keyword-input")?.value.trim() || "";
  return JSON.stringify([dataTier(currentMode), currentWalkMin, currentCategory, kw, currentAnchor.type, currentAnchor.lat, currentAnchor.lon]);
}
let showOtherPlaces = false;
let openOnlyFilter = false;
// Fold big same-building clusters (food courts / malls) by default so one building can't fill the list
let foldMallAddress = true;
const MALL_FOLD_MIN = 5; // shops at one street number before it counts as a cluster
const MALL_FOLD_KEEP = 3; // shops still shown per cluster while folded
let showFoodMap = false;
let foodMapInstance = null;
function destroyFoodMap() {
  if (!foodMapInstance) return;
  try {
    foodMapInstance.remove();
  } catch {
    /* ignore */
  }
  foodMapInstance = null;
}
let luckyPickKey = null;

/** Shop came only from OpenStreetMap (no Google listing to confirm it is still open). */
export function isFreeMapOnly(p) {
  return Boolean(p?.osm_supplement || p?.source === "osm_preview");
}

/** Never draw a shop someone flagged as closed or moved. */
export function luckyUnsafe(p) {
  return ["closed", "moved"].includes(p?.closure_flag?.level) || Boolean(p?.maybe_closed);
}
const HIDE_EXTRA_KEY = "twtf_food_hide_extra";
const parseKeywords = (text) =>
  String(text || "")
    .split(/[,，、;；\n]/)
    .map((s) => s.trim())
    .filter(Boolean)
    .slice(0, 30);
let extraHidden = (() => {
  try {
    return parseKeywords(localStorage.getItem(HIDE_EXTRA_KEY));
  } catch {
    return [];
  }
})();
let lastPlaces = [];
const SORT_KEY = "twtf_food_sort";
const SORTS = [
  { id: "rec", label: "推薦" },
  { id: "near", label: "最近" },
  { id: "rating", label: "高分" },
  { id: "popular", label: "熱門" },
  { id: "trend", label: "近期熱門" },
];
let currentSort = (() => {
  try {
    const v = localStorage.getItem(SORT_KEY);
    return SORTS.some((s) => s.id === v) ? v : "rec";
  } catch {
    return "rec";
  }
})();

/** Re-order ranked rows by the chosen sort; "rec" keeps the mode's recommendation order. */
function sortRows(rows) {
  if (currentSort === "rec") return rows;
  const walk = (r) => r.place.walk_m ?? r.place.distance_m ?? 1e9;
  const cmp = {
    near: (a, b) => walk(a) - walk(b),
    // Few reviews make a rating noisy: shops with under 20 reviews go after the rest
    rating: (a, b) =>
      ((b.place.review_count ?? 0) >= 20) - ((a.place.review_count ?? 0) >= 20) ||
      (b.place.rating ?? 0) - (a.place.rating ?? 0) ||
      (b.place.review_count ?? 0) - (a.place.review_count ?? 0),
    popular: (a, b) => (b.place.review_count ?? 0) - (a.place.review_count ?? 0),
    // Reviews gained in the last ~30 days (recorded by the server); shops without history last
    trend: (a, b) =>
      (b.place.review_growth?.per_30d ?? -1) - (a.place.review_growth?.per_30d ?? -1) ||
      (b.place.review_count ?? 0) - (a.place.review_count ?? 0),
  }[currentSort];
  return [...rows].sort(cmp);
}

function toolbarHtml(matchedCount, othersCount) {
  const count = othersCount
    ? `<strong>${matchedCount}</strong> 家符合<span class="food-toolbar-sub">・另 ${othersCount} 家</span>`
    : `共 <strong>${matchedCount}</strong> 家`;
  const options = SORTS.map((s) => `<option value="${s.id}" ${s.id === currentSort ? "selected" : ""}>${s.label}</option>`).join("");
  return `<div class="food-toolbar"><div class="food-toolbar-count">${count}</div><label class="food-sort">排序 <select class="js-food-sort">${options}</select></label></div>`;
}
let searchSeq = 0; // ignore responses from searches the user has already replaced

/** Notice card with optional action buttons: [{ id, label, primary }] */
function foodNoticeHtml(kind, title, detail = "", actions = []) {
  const buttons = actions
    .map(
      (a) =>
        `<button class="btn ${a.primary ? "btn-primary" : "btn-outline"} btn-sm js-food-action" data-action="${escapeHtml(a.id)}" type="button">${escapeHtml(a.label)}</button>`
    )
    .join("");
  return `
    <div class="food-notice ${kind}" role="${kind === "error" ? "alert" : "status"}">
      <div class="food-notice-title">${escapeHtml(title)}</div>
      ${detail ? `<div class="food-notice-detail">${escapeHtml(detail)}</div>` : ""}
      ${buttons ? `<div class="food-notice-actions">${buttons}</div>` : ""}
    </div>
  `;
}

function bindFoodActions(container) {
  container.querySelectorAll(".js-food-action").forEach((btn) => {
    btn.addEventListener("click", () => {
      const action = btn.dataset.action;
      if (action === "widen") {
        currentWalkMin = WALK_LIMITS[WALK_LIMITS.length - 1];
        renderRadiusChips();
      } else if (action === "clear-kw") {
        document.getElementById("food-keyword-input").value = "";
      }
      searchFood();
    });
  });
}

/** Source line shown above results: short and user-facing (no env var names). */
function sourceNoteHtml(data) {
  if (data.basic_fallback) {
    const why = data.budget_unknown ? "暫時無法確認評分額度，約 1 分鐘後再試" : "評分額度已用完";
    return `<div class="food-source-note">Google 地圖資料（基本）・已排除 Google 標示歇業的店。${why}，這次沒有評分與營業時間（不會扣款）。${overtureNote(data)}</div>`;
  }
  if (data.mode === "google_places") {
    const walk = !(data.places || []).length ? "" : data.walking_routed ? "・步行時間依實際路線" : "・步行時間為直線估算";
    return `<div class="food-source-note">Google 地圖資料${data.cached ? "（近期快取）" : ""}・已排除歇業${walk}${overtureNote(data)}</div>`;
  }
  if (data.budget_exhausted) {
    return `<div class="food-source-note">💰 ${escapeHtml(data.places_error || "Google 免費額度已用完")}（不會扣款）。店家可能不完整，建議點「菜色・現況」確認。</div>`;
  }
  const fallback = data.places_error ? "Google 暫時無法查詢，" : "";
  const stale = data.osm_stale ? `<div class="food-source-note">🕘 ${escapeHtml(data.osm_error || "顯示較舊資料")}</div>` : "";
  return `${stale}<div class="food-source-note">${fallback}資料來源：© OpenStreetMap 貢獻者（ODbL 授權免費圖資，店家可能不完整或已歇業，建議點「菜色・現況」確認）${overtureNote(data)}</div>`;
}

/** Attribution when some shops were checked against Overture Maps. */
function overtureNote(data) {
  return (data.places || []).some((p) => p.maybe_closed) ? "；歇業比對：© Overture Maps Foundation（CDLA-Permissive-2.0）" : "";
}

const FILTERS_OPEN_KEY = "twtf_food_filters_open";

/** One line on the collapsed filter drawer, so active filters are visible without opening it. */
function updateFilterSummary() {
  const el = document.getElementById("food-filters-summary");
  if (!el) return;
  const parts = [`${currentWalkMin} 分內`, currentAnchor.label]; // narrow box: the limit must stay readable
  if (currentCategory !== "all") parts.push(CATEGORIES.find((c) => c.id === currentCategory)?.label || "");
  if (extraHidden.length) parts.push(`另隱藏 ${extraHidden.length} 家`);
  el.textContent = parts.filter(Boolean).join("・");
}

function renderModeChips() {
  const row = document.getElementById("food-mode-chips");
  const hintEl = document.getElementById("food-mode-hint");
  if (!row) return;
  row.innerHTML = FOOD_MODES.map(
    (m) =>
      `<button class="food-mode-chip ${m.id === currentMode ? "active" : ""}" role="radio" aria-checked="${m.id === currentMode}" data-mode="${m.id}" type="button">${escapeHtml(m.label)}</button>`
  ).join("");
  if (hintEl) {
    const hint = FOOD_MODES.find((m) => m.id === currentMode)?.hint || "";
    hintEl.textContent = modeIsAuto ? `🕒 依現在時段自動選擇・${hint}` : hint;
  }
  row.querySelectorAll(".food-mode-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (btn.dataset.mode === currentMode && !modeIsAuto) return;
      currentMode = btn.dataset.mode;
      modeIsAuto = false;
      try {
        localStorage.setItem(MODE_STORAGE_KEY, JSON.stringify({ mode: currentMode, at: Date.now() }));
      } catch {
        /* storage unavailable: mode just won't be remembered */
      }
      if (!walkMinPicked && MODE_WALK_MIN[currentMode]) currentWalkMin = MODE_WALK_MIN[currentMode];
      currentCategory = "all";
      showOtherPlaces = false;
      renderModeChips();
      renderCategoryChips();
      renderRadiusChips();
      // Same data, different ranking: no new search (and no Google quota) needed
      if (lastListData && lastListData._signature === searchSignature()) {
        renderPlaceList(document.getElementById("food-results"), lastListData);
      } else {
        searchFood();
      }
    });
  });
}

export function initFoodModule() {
  updatePersonalBar();
  const filters = document.getElementById("food-filters");
  if (filters) {
    try {
      filters.open = localStorage.getItem(FILTERS_OPEN_KEY) === "1";
    } catch {
      /* default: collapsed */
    }
    filters.addEventListener("toggle", () => {
      try {
        localStorage.setItem(FILTERS_OPEN_KEY, filters.open ? "1" : "0");
      } catch {
        /* not remembered */
      }
    });
  }
  document.getElementById("food-personal-bar")?.addEventListener("click", () => openPersonalPanel());
  const extraInput = document.getElementById("food-hide-extra");
  if (extraInput) {
    extraInput.value = extraHidden.join(", ");
    extraInput.addEventListener("change", () => {
      extraHidden = parseKeywords(extraInput.value);
      extraInput.value = extraHidden.join(", ");
      try {
        localStorage.setItem(HIDE_EXTRA_KEY, extraHidden.join(","));
      } catch {
        /* not remembered */
      }
      updateFilterSummary();
      if (lastListData) renderPlaceList(document.getElementById("food-results"), lastListData);
    });
  }
  renderModeChips();
  renderAnchorChips();
  renderCategoryChips();
  renderRadiusChips();

  // Favourites / eaten / notes / hidden names changed on another device
  window.addEventListener("twtf:synced", (e) => {
    const keys = e.detail?.keys || [];
    if (!keys.some((k) => String(k).startsWith("twtf_food_"))) return;
    if (keys.includes(HIDE_EXTRA_KEY)) {
      try {
        extraHidden = parseKeywords(localStorage.getItem(HIDE_EXTRA_KEY));
      } catch {
        extraHidden = [];
      }
      if (extraInput) extraInput.value = extraHidden.join(", ");
      updateFilterSummary();
    }
    updatePersonalBar();
    if (lastListData) renderPlaceList(document.getElementById("food-results"), lastListData);
  });

  const kwInput = document.getElementById("food-keyword-input");
  const btn = document.getElementById("food-search-btn");
  btn.addEventListener("click", () => searchFood());
  kwInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") searchFood();
  });

  const modal = document.getElementById("food-modal");
  document.getElementById("food-modal-close").addEventListener("click", () => {
    modal.classList.remove("open");
  });
  modal.addEventListener("click", (e) => {
    if (e.target === modal) modal.classList.remove("open");
  });
  // Keyboard / screen reader: Esc closes; focus moves into the sheet and back afterwards.
  // Watching the class covers every opener (analysis, saved list, new-shops panel).
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && modal.classList.contains("open")) modal.classList.remove("open");
  });
  let returnFocus = null;
  new MutationObserver(() => {
    const open = modal.classList.contains("open");
    if (open && !returnFocus) {
      returnFocus = document.activeElement;
      document.getElementById("food-modal-close")?.focus({ preventScroll: true });
    } else if (!open && returnFocus) {
      if (document.contains(returnFocus)) returnFocus.focus({ preventScroll: true });
      returnFocus = null;
    }
  }).observe(modal, { attributes: true, attributeFilter: ["class"] });
}

const RECENT_ANCHORS_KEY = "twtf_food_recent_anchors";
function loadRecentAnchors() {
  try {
    const raw = JSON.parse(localStorage.getItem(RECENT_ANCHORS_KEY) || "[]");
    return Array.isArray(raw) ? raw.filter((a) => a && a.label && a.lat != null && a.lon != null).slice(0, 3) : [];
  } catch {
    return [];
  }
}
function rememberRecentAnchor(anchor) {
  if (!anchor || anchor.type === "gps" || anchor.lat == null || anchor.lon == null || !anchor.label) return;
  try {
    const prev = loadRecentAnchors().filter((a) => a.label !== anchor.label);
    const next = [{ type: "recent", label: anchor.label, lat: anchor.lat, lon: anchor.lon }, ...prev].slice(0, 3);
    localStorage.setItem(RECENT_ANCHORS_KEY, JSON.stringify(next));
  } catch {
    /* ignore */
  }
}

export function setFoodAnchorAndSearch(anchor) {
  currentAnchor = anchor;
  rememberRecentAnchor(anchor);
  renderAnchorChips();
  searchFood();
}

export function renderAnchorChips() {
  const row = document.getElementById("food-anchor-chips");
  if (!row) return;

  const anchors = [{ type: "gps", label: "📍 目前位置", lat: state.userLat, lon: state.userLon }];
  for (const r of loadRecentAnchors()) {
    if (!anchors.some((a) => a.label === r.label)) anchors.push(r);
  }
  if (state.selectedStop) {
    anchors.push({
      type: "stop",
      label: `🚌 ${state.selectedStop.name}`,
      lat: state.selectedStop.lat,
      lon: state.selectedStop.lon,
    });
  }
  if (state.selectedMrt) {
    anchors.push({
      type: "mrt",
      label: `🚇 ${state.selectedMrt.name}`,
      lat: state.selectedMrt.lat,
      lon: state.selectedMrt.lon,
    });
  }
  // Any anchor set from elsewhere (a route's transfer stop, a map pin...) gets its own chip,
  // so it's always visible what the list is centred on
  if (currentAnchor.lat != null && !anchors.some((a) => a.label === currentAnchor.label)) {
    anchors.push(currentAnchor);
  }

  row.innerHTML = anchors
    .map(
      (a) =>
        `<button class="chip ${a.label === currentAnchor.label ? "active" : ""}" data-type="${escapeHtml(a.type)}" data-lat="${a.lat}" data-lon="${a.lon}" data-label="${escapeHtml(a.label)}" type="button">${escapeHtml(a.label)}</button>`
    )
    .join("");

  row.querySelectorAll(".chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      const isGps = btn.dataset.type === "gps";
      currentAnchor = {
        type: btn.dataset.type,
        label: btn.dataset.label,
        // "目前位置" must follow live GPS, not the coordinates from when the chips were drawn
        lat: isGps ? null : Number(btn.dataset.lat),
        lon: isGps ? null : Number(btn.dataset.lon),
      };
      renderAnchorChips();
      searchFood();
    });
  });
  updateFilterSummary();
}

function renderCategoryChips() {
  const row = document.getElementById("food-category-chips");
  row.innerHTML = CATEGORIES.map(
    (c) =>
      `<button class="chip ${c.id === currentCategory ? "active" : ""}" data-cat="${c.id}" type="button">${c.label}</button>`
  ).join("");
  row.querySelectorAll(".chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      currentCategory = btn.dataset.cat;
      renderCategoryChips();
      searchFood();
    });
  });
  updateFilterSummary();
}

function renderRadiusChips() {
  const row = document.getElementById("food-radius-chips");
  row.innerHTML = WALK_LIMITS.map(
    (m) =>
      `<button class="chip ${m === currentWalkMin ? "active" : ""}" data-m="${m}" type="button">🚶 ${m} 分內</button>`
  ).join("");
  row.querySelectorAll(".chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      currentWalkMin = Number(btn.dataset.m);
      walkMinPicked = true;
      renderRadiusChips();
      searchFood();
    });
  });
  updateFilterSummary();
}

/** @param {{ more?: boolean }} [opts] more: also scan sub-areas (uses a few extra Places calls). */
// Picked "my location" while the list was built around the default spot: search again there
window.addEventListener("twtf:location", (e) => {
  if (!e.detail?.manual || currentAnchor.lat != null) return;
  if (document.getElementById("view-food")?.classList.contains("active")) searchFood();
});

export async function searchFood(opts = {}) {
  const more = opts.more === true;
  const osmExtra = opts.osmExtra === true;
  const kw = document.getElementById("food-keyword-input").value.trim();
  const noteEl = document.getElementById("food-status-note");
  const listEl = document.getElementById("food-results");

  const seq = ++searchSeq;
  const signature = searchSignature();
  lastListData = null; // other actions must not redraw the previous place's list over this search
  luckyPickKey = null;
  destroyFoodMap();
  const radiusLabel = `步行 ${currentWalkMin} 分鐘`;
  const usesGps = currentAnchor.lat == null;
  noteEl.innerHTML = "";
  listEl.setAttribute("aria-busy", "true");
  listEl.innerHTML = `
    <div class="food-loading" role="status">${usesGps ? "📍 正在取得目前位置…" : `正在搜尋${escapeHtml(currentAnchor.label)}附近 ${radiusLabel} 的店家…`}</div>
    <div class="skeleton"></div><div class="skeleton" style="margin-top:8px;"></div>
  `;
  if (usesGps) {
    // Distances are only as good as the anchor: refresh GPS if it is older than a minute
    await getFreshLocation({ maxAgeMs: 60000, timeoutMs: 6000 });
    if (seq !== searchSeq) return;
    const loadingEl = listEl.querySelector(".food-loading");
    if (loadingEl) {
      loadingEl.textContent = "🍽️ 正在搜尋附近營業中店家…";
    }
  }
  const lat = currentAnchor.lat ?? state.userLat;
  const lon = currentAnchor.lon ?? state.userLon;
  const gpsNote = usesGps
    ? `<div class="loc-status ${locationIsDefault() ? "is-warn" : ""}">${escapeHtml(locationStatusText())} ${pickLocationButtonHtml()}</div>`
    : "";

  try {
    const data = await apiFetch(
      `/api/food/nearby?lat=${lat}&lon=${lon}&radius=${searchRadiusM()}&category=${encodeURIComponent(currentCategory)}&q=${encodeURIComponent(kw)}&mode=${encodeURIComponent(currentMode)}${more ? "&more=1" : ""}${osmExtra ? "&osm_extra=1" : ""}`
    );
    if (seq !== searchSeq) return;
    listEl.removeAttribute("aria-busy");
    data._signature = signature;
    lastPlaces = data.places || [];

    // A failed data source must not look like "no restaurants here"
    if (!lastPlaces.length && data.osm_error) {
      noteEl.innerHTML = "";
      listEl.innerHTML = foodNoticeHtml("error", "店家資料暫時無法取得", data.osm_error, [
        { id: "retry", label: "↻ 重試", primary: true },
      ]);
      bindFoodActions(listEl);
      return;
    }

    noteEl.innerHTML = gpsNote + sourceNoteHtml(data);

    if (!lastPlaces.length) {
      const actions = [];
      const maxMin = WALK_LIMITS[WALK_LIMITS.length - 1];
      if (currentWalkMin < maxMin) actions.push({ id: "widen", label: `改搜步行 ${maxMin} 分內`, primary: true });
      if (kw) actions.push({ id: "clear-kw", label: `清除關鍵字「${kw}」` });
      listEl.innerHTML = foodNoticeHtml(
        "empty",
        `${radiusLabel} 內找不到符合條件的店家`,
        kw ? "可以擴大範圍，或換個關鍵字試試。" : "可以擴大搜尋範圍或換個分類。",
        actions
      );
      bindFoodActions(listEl);
      return;
    }

    applyExtras(lastPlaces);
    renderPlaceList(listEl, data);
    fetchExtras(data.places || [], { lat, lon, radius: searchRadiusM() }).then((got) => {
      if (got && seq === searchSeq && lastListData === data && applyExtras(data.places || [])) {
        renderPlaceList(listEl, data);
      }
    });
  } catch (err) {
    if (seq !== searchSeq) return;
    listEl.removeAttribute("aria-busy");
    noteEl.innerHTML = "";
    listEl.innerHTML = foodNoticeHtml("error", "搜尋失敗", err.message || "請檢查網路連線後再試。", [
      { id: "retry", label: "↻ 重試", primary: true },
    ]);
    bindFoodActions(listEl);
  }
}

const OPEN_BADGE_CLASS = { open: "is-open", closing_soon: "is-closing", closed: "is-closed" };

function priceText(p) {
  if (p.price_from != null && p.price_to != null) return `NT$${p.price_from}–${p.price_to}`;
  if (p.price_from != null) return `NT$${p.price_from} 起`;
  if (p.price_to != null) return `NT$${p.price_to} 內`;
  if (p.price_level != null && p.price_level > 0) return "$".repeat(p.price_level);
  const note = p.dish_note;
  if (note?.price_from != null) {
    const range = note.price_to != null && note.price_to !== note.price_from ? `${note.price_from}–${note.price_to}` : `${note.price_from}`;
    return `約 NT$${range}/人（食記）`;
  }
  return "";
}

/** Sources (reviews + articles) that mention a dish; null when an older analysis did not record them. */
export function dishMentions(d) {
  if (d?.mentions != null) return d.mentions;
  return d?.review_mentions == null ? null : d.review_mentions + (d.article_mentions || 0);
}

/** "必點" needs two or more sources; one is just someone's tip. */
export function dishLevel(d) {
  const n = dishMentions(d);
  return n == null ? "推薦" : n >= 2 ? "必點" : n === 1 ? "有人推薦" : "依據不明";
}

/** "2 則評論、1 篇食記提到" */
export function dishEvidenceText(d) {
  if (d?.review_mentions == null) return "";
  const bits = [];
  if (d.review_mentions) bits.push(`${d.review_mentions} 則評論`);
  if (d.article_mentions) bits.push(`${d.article_mentions} 篇食記`);
  return bits.length ? `${bits.join("、")}提到` : "AI 沒有標明出處，僅供參考";
}

/** "🍽️ 必點：牛肉麵 NT$180・有人推薦：滷味" from an earlier AI analysis, if any (two dishes). */
function dishLineHtml(note) {
  const dishes = note?.dishes || [];
  if (!dishes.length) return "";
  const groups = new Map();
  for (const d of dishes.slice(0, 2)) {
    const price = /\d/.test(d.price_hint || "") ? ` <span class="dish-price">${escapeHtml(d.price_hint)}</span>` : "";
    groups.set(dishLevel(d), [...(groups.get(dishLevel(d)) || []), `${escapeHtml(d.name)}${price}`]);
  }
  return `<div class="food-dishes">🍽️ ${[...groups].map(([level, names]) => `<strong>${level}</strong> ${names.join("、")}`).join("・")}</div>`;
}

/** One-line warning with the evidence behind a closure flag (review quote or AI summary). */
function closureWarningHtml(flag) {
  if (flag?.source === "google") {
    return `<div class="closure-warning is-closed">⛔ ${GOOGLE_CLOSED_REASON}（之前查到的紀錄，出發前請確認）</div>`;
  }
  if (!flag || !CLOSURE_REASON[flag.level]) return "";
  const when = flag.days_ago != null ? `${flag.days_ago} 天前評論` : flag.source === "ai" ? "AI 查證" : "近期評論";
  const quote = flag.snippet ? `：「…${escapeHtml(flag.snippet)}…」` : "";
  return `<div class="closure-warning ${flag.level === "closed" ? "is-closed" : ""}">⚠️ ${escapeHtml(CLOSURE_REASON[flag.level])}（${escapeHtml(when)}${quote}）</div>`;
}

/** Walking time and distance: the same numbers wherever the shop is shown. */
export function walkText(p) {
  return p.walk_source === "route" ? { min: `${p.walk_min}`, metres: `${p.walk_m}m` } : { min: `約 ${p.walk_min ?? "?"}`, metres: `${p.distance_m ?? "?"}m` };
}

function placeCardHtml(row, idx) {
  const { place: p, info } = row;
  // The closure warning line already explains itself; don't repeat it as a tag
  const reasons = row.reasons.filter((r) => r !== CLOSURE_REASON[p.closure_flag?.level] && r !== GOOGLE_CLOSED_REASON && r !== AVOID_REASON);
  const badge = info.label && p.closure_flag?.source !== "google"
    ? `<span class="open-badge ${OPEN_BADGE_CLASS[info.state] || ""}" ${p.hours_source === "osm" ? 'title="營業時間來自 OpenStreetMap"' : ""}>${escapeHtml(info.label)}${p.hours_source === "osm" ? "・OSM" : ""}</span>`
    : "";
  const facts = [];
  if (p.rating != null) facts.push(`⭐ <strong>${Number(p.rating).toFixed(1)}</strong><span class="food-fact-sub">（${(p.review_count ?? 0).toLocaleString()}）</span>`);
  else if (p.basic_info) facts.push(`<span class="food-fact-sub" title="最近店家這一輪只取基本資料（省額度），評分可在店家詳細或 Google 地圖查看">⭐ 未取評分</span>`);
  facts.push(
    p.walk_source === "route"
      ? `🚶 <strong>${p.walk_min}</strong> 分<span class="food-fact-sub">・${p.walk_m}m</span>`
      : `🚶 約 <strong>${p.walk_min}</strong> 分<span class="food-fact-sub">・${p.distance_m}m</span>`
  );
  const price = priceText(p);
  if (price) facts.push(`💰 ${escapeHtml(price)}`);

  const tags = [];
  if (row.eatenDaysAgo != null) {
    tags.push(row.eatenDaysAgo === 0 ? "🍽️ 今天吃過" : `🍽️ ${row.eatenDaysAgo} 天前吃過`);
  }
  if (p.good_for_groups) tags.push("👥 適合團體");
  if (p.reservable) tags.push("📅 可訂位");
  const expanded = expandedCards.has(placeKey(p));
  const note = getPlaceNote(p);
  const growth = p.review_growth;
  if (growth?.per_30d >= TREND_MIN_REVIEWS) tags.push(`🔥 近 30 天約 +${growth.per_30d} 則評論`);
  const ex = p.extra || {};
  if (p.osm_supplement) tags.push("🗺️ OSM 巷弄補漏");
  if (ex.hygiene) tags.push(`🧼 衛生評核「${ex.hygiene.grade}」`);
  if (ex.veg) tags.push(`🌱 ${ex.veg}`);
  if (ex.cuisine) tags.push(`🍜 ${ex.cuisine}`);

  return `
    <div class="card food-card ${row.reasons.length ? "is-mismatch" : ""} ${expanded ? "is-expanded" : ""}">
      <div class="food-card-head">
        <div class="food-card-title">
          <span class="food-card-name">${escapeHtml(p.name)}</span>
          ${badge}
        </div>
        <div class="food-card-icons">
          <button class="food-icon-btn js-fav-place ${row.favorite ? "is-on" : ""}" data-idx="${idx}" type="button" aria-pressed="${row.favorite}" aria-label="${row.favorite ? "取消收藏" : "收藏"}" title="${row.favorite ? "取消收藏" : "收藏"}">${row.favorite ? "★" : "☆"}</button>
        </div>
      </div>
      <div class="food-facts">${facts.map((f) => `<span class="food-fact">${f}</span>`).join('<span class="food-dot">・</span>')}</div>
      ${reasons.length ? `<div class="food-tags">${reasons.map((r) => `<span class="food-tag is-reason">${escapeHtml(r)}</span>`).join("")}</div>` : ""}
      ${dishLineHtml(p.dish_note)}
      ${closureWarningHtml(p.closure_flag)}
      ${
        note
          ? `<div class="food-personal-note ${note.avoid ? "is-avoid" : ""}">${[note.avoid ? "🚫 不再回訪" : "", note.text ? `📝 ${escapeHtml(note.text)}` : ""].filter(Boolean).join("・")}</div>`
          : ""
      }
      <div class="food-card-actions">
        <button class="btn ${p.dish_note ? "btn-outline" : "btn-primary"} btn-sm food-act-main js-analyze-place" data-idx="${idx}" type="button">${p.dish_note ? "✨ 完整分析" : "✨ 菜色・現況"}</button>
        <a class="btn btn-dark btn-sm" href="${buildWalkNavUrl(p.lat, p.lon, p.name)}" target="_blank" rel="noopener">🧭 導航</a>
        <a class="btn btn-outline btn-sm" href="${escapeHtml(safeHttpUrl(p.google_maps_url))}" target="_blank" rel="noopener" aria-label="在 Google 地圖查看">🗺️</a>
        <button class="btn btn-soft btn-sm js-food-expand" data-idx="${idx}" type="button" aria-expanded="${expanded}">${expanded ? "收合" : "更多"}</button>
      </div>
      <div class="food-card-more">
        ${p.type_label || p.address ? `<div class="meta-line">${escapeHtml([p.type_label, shortAddress(p.address)].filter(Boolean).join(" · "))}</div>` : ""}
        ${tags.length ? `<div class="food-tags">${tags.map((t) => `<span class="food-tag">${escapeHtml(t)}</span>`).join("")}</div>` : ""}
        ${p.dish_note?.complaint ? `<div class="food-complaint">👎 近期常被提：${escapeHtml(p.dish_note.complaint)}</div>` : ""}
        <div class="food-card-actions">
          <button class="btn btn-outline btn-sm js-ate-place" data-idx="${idx}" type="button" aria-pressed="${row.eatenDaysAgo === 0}">${row.eatenDaysAgo === 0 ? "✓ 今天吃過（取消）" : "🍽️ 記錄吃過"}</button>
          <button class="btn btn-outline btn-sm js-mark-closed" data-idx="${idx}" type="button">🚪 已倒閉，別再顯示</button>
        </div>
      </div>
    </div>
  `;
}

let lastListData = null;
const expandedCards = new Set(); // cards opened with 「更多」, kept across re-draws
const TREND_MIN_REVIEWS = 15; // "🔥" tag only for clearly busy shops
// Free extra facts per shop (hygiene grade, OSM cuisine / vegetarian / hours, closure marks),
// fetched once per shop per visit from /api/food/enrich (no paid API involved).
const extrasCache = new Map();

/** Copy cached extras onto place objects; true if anything changed. */
function applyExtras(places) {
  let changed = false;
  for (const p of places) {
    const ex = extrasCache.get(placeKey(p));
    if (!ex || p.extra === ex) continue;
    p.extra = ex;
    // No hours from Google: use OpenStreetMap's (marked as such on the card)
    if (ex.osm_hours && !effectiveHours(p.hours) && p.open_now == null) {
      const osmHours = parseOsmHours(ex.osm_hours);
      if (osmHours) {
        p.hours = osmHours;
        p.hours_source = "osm";
      }
    }
    if (ex.closure_flag && (!p.closure_flag || ex.closure_flag.source === "google")) p.closure_flag = ex.closure_flag;
    changed = true;
  }
  return changed;
}

/** Ask the backend for extras of shops not looked up yet; true when new data arrived. */
async function fetchExtras(places, center) {
  const todo = places.filter((p) => p.name && (!extrasCache.has(placeKey(p)) || extrasCache.get(placeKey(p))._partial)).slice(0, 80);
  if (!todo.length) return false;
  const body = {
    places: todo.map((p) => ({
      key: placeKey(p),
      place_id: p.place_id || null,
      name: p.name,
      address: p.address || "",
      lat: p.lat,
      lon: p.lon,
    })),
    ...(center || {}),
  };
  try {
    const res = await apiFetch("/api/food/enrich", { method: "POST", body: JSON.stringify(body) });
    // OSM still loading on the server: keep what we got, and ask again on the next search / open
    for (const p of todo) extrasCache.set(placeKey(p), { ...(res.extras?.[placeKey(p)] || {}), ...(res.osm_pending ? { _partial: true } : {}) });
    return true;
  } catch {
    return false; // extras are optional
  }
}

/** "Other free sources" card in the shop analysis. */
function extraCardHtml(ex) {
  if (!ex) return "";
  const rows = [];
  const notes = [];
  if (ex.hygiene) {
    rows.push(`🧼 臺北市衛生局評核：<strong>${escapeHtml(ex.hygiene.grade)}</strong><span class="food-fact-sub">（名單店名：${escapeHtml(ex.hygiene.name)}）</span>`);
    notes.push("衛生評核來自臺北市政府開放資料（只列「優」「良」的店）");
  }
  if (ex.cuisine) rows.push(`🍜 料理類型：${escapeHtml(ex.cuisine)}`);
  if (ex.veg) rows.push(`🌱 ${escapeHtml(ex.veg)}`);
  if (ex.osm_hours) rows.push(`🕒 營業時間（OSM）：${escapeHtml(ex.osm_hours)}`);
  if (ex.website) {
    rows.push(`🔗 <a href="${escapeHtml(safeHttpUrl(ex.website))}" target="_blank" rel="noopener">店家網站</a>`);
  }
  if (ex.cuisine || ex.veg || ex.osm_hours || ex.website) notes.push("料理類型、素食、網站來自 OpenStreetMap 志工資料，可能不完整");
  if (!rows.length) return "";
  return `
    <div class="card" style="padding:11px 12px;">
      <div style="font-weight:700;margin-bottom:4px;">📚 其他免費來源</div>
      ${rows.map((r) => `<div style="font-size:13.5px;margin-top:3px;">${r}</div>`).join("")}
      <div class="meta-line" style="font-size:11.5px;margin-top:6px;">${escapeHtml(notes.join("；"))}。</div>
    </div>`;
}

/** Strip Taiwan zip, country, all 22 cities/counties (trad/simp), district/township, and village. */
function shortAddress(addr) {
  return String(addr || "")
    .replace(/^\d{3,6}\s*/, "")
    .replace(/^(台灣|臺灣)/, "")
    .replace(/^(?:台北|臺北|新北|桃園|桃园|台中|臺中|台南|臺南|高雄|基隆|新竹|嘉義|嘉义|苗栗|彰化|南投|雲林|云林|屏東|屏东|宜蘭|宜兰|花蓮|花莲|台東|臺東|台东|澎湖|金門|金门|連江|连江)[市縣县]/, "")
    .replace(/^[^\s區区市鎮镇鄉乡]{1,4}[區区市鎮镇鄉乡]/, "")
    .replace(/^[^\s里村]{1,4}[里村]/, "")
    .trim();
}

/**
 * Google returns at most 20 shops per query, so busy areas look sparse. This offers a
 * sub-area scan (a few extra calls from the same free budget), or reports what it found.
 */
function scanMoreHtml(data) {
  if (data.mode !== "google_places") return "";
  const ex = data.expanded;
  if (ex) {
    const msg = ex.added
      ? `🔎 已掃描周邊，多找到 ${ex.added} 家`
      : "🔎 已掃描周邊，沒有找到更多店家";
    const partial = ex.complete ? "" : "（今日額度不足，只掃了部分區域）";
    return `<div class="food-source-note food-scan-done">${msg}${partial}</div>`;
  }
  if (document.getElementById("food-keyword-input")?.value.trim()) return "";
  return `
    <button class="btn btn-outline food-scan-more js-food-scan-more" type="button">
      🔎 店家太少？掃描周邊更多店家
      <span class="food-scan-cost">會多用最多 6 次 Google 免費額度，結果保留 1 天</span>
    </button>`;
}

/** Extract street + building number (e.g. "松智路17號") to detect dense mall clusters. */
function buildingKey(addr) {
  const s = shortAddress(addr).replace(/\s+/g, "");
  const m = s.match(/([^\d]{2,8}(?:路|街|大道)(?:[一二三四五六七八九十\d]+段)?(?:\d+巷)?(?:\d+弄)?\d+號)/);
  return m ? m[1] : "";
}

function renderPlaceList(listEl, data) {
  lastListData = data;
  const hasGoogleData = data.mode === "google_places" && (data.places || []).some((p) => p.rating != null);
  const { matched, others, markedClosed } = rankPlaces(data.places || [], currentMode, taipeiMinuteOfWeek(), {
    hasGoogleData,
    personal: personalContext(),
    keyOf: placeKey,
    maxWalkMin: currentWalkMin,
    extraHidden,
    openOnly: openOnlyFilter,
  });
  const hiddenChainCount = others.filter((r) => r.hiddenChain).length;
  const modeLabel = FOOD_MODES.find((m) => m.id === currentMode)?.label || "";
  const shownAll = sortRows(matched);
  const rest = sortRows(others);

  // Detect malls / food courts flooding the list (>= MALL_FOLD_MIN shops at the same street number)
  const bCounts = new Map();
  for (const r of shownAll) {
    const bk = buildingKey(r.place.address);
    if (bk) bCounts.set(bk, (bCounts.get(bk) || 0) + 1);
  }
  const clusters = [...bCounts.entries()].filter(([, cnt]) => cnt >= MALL_FOLD_MIN).sort((a, b) => b[1] - a[1]);
  const clusterSet = new Set(clusters.map(([bk]) => bk));
  const topBuilding = clusters.length ? clusters[0][0] : "";
  const clusterShopCount = clusters.reduce((sum, [, cnt]) => sum + cnt, 0);

  let shown = shownAll;
  let foldedMallRows = [];
  if (foldMallAddress && clusters.length) {
    const kept = new Map();
    shown = [];
    for (const r of shownAll) {
      const bk = buildingKey(r.place.address);
      if (bk && clusterSet.has(bk)) {
        const n = kept.get(bk) || 0;
        if (n < MALL_FOLD_KEEP) {
          shown.push(r);
          kept.set(bk, n + 1);
        } else {
          foldedMallRows.push(r);
        }
      } else {
        shown.push(r);
      }
    }
  }
  const clusterLabel = clusters.length > 1 ? `${clusters.length} 棟共 ${clusterShopCount} 家` : `${topBuilding} ${clusterShopCount} 家`;
  const combinedRest = foldedMallRows.length ? [...foldedMallRows, ...rest] : rest;
  lastPlaces = [...shown, ...combinedRest].map((r) => r.place);

  let html = toolbarHtml(shown.length, combinedRest.length);
  html += `
    <div class="chips-row food-list-tools">
      <button class="chip js-food-open-only ${openOnlyFilter ? "active" : ""}" type="button">🟢 只看營業中</button>
      <button class="chip js-food-map-toggle ${showFoodMap ? "active" : ""}" type="button">🗺️ ${showFoodMap ? "回清單" : "地圖看店"}</button>
      <button class="chip js-food-lucky" type="button">🎲 幫我抽一家</button>
      ${
        topBuilding
          ? `<button class="chip js-food-fold-mall ${foldMallAddress ? "active" : ""}" type="button">🏢 ${foldMallAddress ? "展開" : "摺疊"}同棟（${escapeHtml(clusterLabel)}）</button>`
          : ""
      }
    </div>
  `;
  if (showFoodMap) {
    html += `<div id="food-leaflet-map" style="height:360px;border-radius:14px;margin:6px 0 12px;border:1px solid var(--border);z-index:1;"></div>`;
  }

  if (luckyPickKey) {
    const pickIdx = lastPlaces.findIndex((p) => placeKey(p) === luckyPickKey);
    const pickPlace = pickIdx >= 0 ? lastPlaces[pickIdx] : null;
    if (pickPlace) {
      html += `
        <div class="card card-guide" style="margin-bottom:10px;">
          <div style="font-size:12px;font-weight:800;color:var(--brand-dark);">🎲 今天就吃這家！</div>
          <div style="font-size:16px;font-weight:800;margin:2px 0;">${escapeHtml(pickPlace.name)}</div>
          <div class="meta-line">🚶 ${walkText(pickPlace).min} 分（${walkText(pickPlace).metres}）${pickPlace.rating ? `・⭐ ${pickPlace.rating}` : ""}${pickPlace.address ? `・${escapeHtml(shortAddress(pickPlace.address))}` : ""}</div>
          <div style="display:flex;gap:8px;margin-top:8px;flex-wrap:wrap;">
            <button class="btn btn-primary btn-sm js-analyze-place" data-idx="${pickIdx}" type="button">✨ 菜色・現況</button>
            <a class="btn btn-dark btn-sm" href="${buildWalkNavUrl(pickPlace.lat, pickPlace.lon, pickPlace.name)}" target="_blank" rel="noopener">🧭 導航前往</a>
            <a class="btn btn-outline btn-sm" href="${escapeHtml(safeHttpUrl(pickPlace.google_maps_url))}" target="_blank" rel="noopener">🗺️ Google 地圖</a>
            <button class="btn btn-soft btn-sm js-food-lucky" type="button">🔄 換抽一家</button>
          </div>
        </div>
      `;
    }
  }

  const kwVal = document.getElementById("food-keyword-input")?.value.trim();
  const osmSup = data.osm_supplemented;
  if (osmSup) {
    html += `<div class="food-source-note food-scan-done">🗺️ ${
      osmSup.added ? `已免費補入 ${osmSup.added} 家 OpenStreetMap 巷弄／美食街店家（0 額度）` : "目前沒有更多 OpenStreetMap 巷弄店家可補入"
    }</div>`;
  }
  if (data.mode === "google_places" && !data.expanded && !kwVal && (data.places || []).length >= 20) {
    html += `
      <div class="food-source-note" style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
        <span>商圈店家密集（單次最多列 60 家），想看更多美食街／巷弄可免費補漏或掃描周邊</span>
        <span style="display:flex;gap:6px;flex-wrap:wrap;">
          ${!osmSup ? `<button class="btn btn-soft btn-sm js-food-osm-extra" type="button">🗺️ 免費補齊巷弄（0 額度）</button>` : ""}
          <button class="btn btn-outline btn-sm js-food-scan-more" type="button">🔎 掃描周邊更多</button>
        </span>
      </div>
    `;
  }
  if (currentMode !== "all" && !hasGoogleData) {
    html += `<div class="food-source-note">「${escapeHtml(modeLabel)}」需要 Google 評分與營業時間才能篩選，目前只依距離排序。</div>`;
  }
  if (!matched.length && combinedRest.length) {
    html += foodNoticeHtml("empty", `附近沒有完全符合條件的店家`, "下面列出最接近條件的店家，並標出不符合的原因。");
  }
  html += shown.map((r, i) => placeCardHtml(r, i)).join("");

  if (combinedRest.length && !shown.length) {
    // Nothing fits: show the closest alternatives directly, no toggle needed
    html += combinedRest.map((r, i) => placeCardHtml(r, i)).join("");
  } else if (combinedRest.length) {
    const open = showOtherPlaces;
    const why = [
      foldedMallRows.length ? `含同棟摺疊 ${foldedMallRows.length} 家` : "",
      hiddenChainCount ? `含 ${hiddenChainCount} 家你設定隱藏的店` : "",
      (() => {
        const n = combinedRest.filter((r) => r.place.maybe_closed).length;
        return n ? `含 ${n} 家可能已歇業` : "";
      })(),
      openOnlyFilter ? "休息中或不符合條件" : currentMode === "all" ? `步行超過 ${currentWalkMin} 分或可能已歇業` : `不符合「${escapeHtml(modeLabel)}」或步行超過 ${currentWalkMin} 分`,
    ]
      .filter(Boolean)
      .join("・");
    html += `
      <button class="food-others-toggle js-food-others" type="button" aria-expanded="${open}">
        <span>${open ? "收合" : "再看"}其他 ${combinedRest.length} 家 ${open ? "▴" : "▾"}</span>
        <span class="food-others-why">${why}</span>
      </button>
      <div class="food-others ${open ? "is-open" : ""}">
        ${combinedRest.map((r, i) => placeCardHtml(r, shown.length + i)).join("")}
      </div>
    `;
  }
  if (markedClosed) {
    html += `<button class="food-others-toggle js-food-closed-list" type="button"><span>🚪 已隱藏 ${markedClosed} 家你標記倒閉的店</span><span class="food-others-why">點這裡查看或復原</span></button>`;
  }
  html += scanMoreHtml(data);
  listEl.innerHTML = html;

  listEl.querySelectorAll(".js-food-scan-more").forEach((btn) => {
    btn.addEventListener("click", () => searchFood({ more: true }));
  });
  listEl.querySelectorAll(".js-food-osm-extra").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (btn.disabled) return;
      btn.disabled = true;
      btn.textContent = "⏳ 載入巷弄中…";
      const lat = currentAnchor.lat ?? state.userLat;
      const lon = currentAnchor.lon ?? state.userLon;
      const kw = document.getElementById("food-keyword-input")?.value.trim() || "";
      try {
        const res = await apiFetch(
          `/api/food/nearby?lat=${lat}&lon=${lon}&radius=${searchRadiusM()}&category=${encodeURIComponent(currentCategory)}&q=${encodeURIComponent(kw)}&mode=${encodeURIComponent(currentMode)}${data.expanded ? "&more=1" : ""}&osm_extra=1`
        );
        res._signature = data._signature;
        applyExtras(res.places || []);
        renderPlaceList(listEl, res);
        const added = res.osm_supplemented?.added || 0;
        showToast(added ? `🗺️ 已免費補入 ${added} 家巷弄／美食街店家！` : "目前沒有更多 OSM 巷弄店家可補入");
      } catch (err) {
        btn.disabled = false;
        btn.textContent = "🗺️ 免費補齊巷弄（0 額度）";
        showToast(err.message || "補齊巷弄失敗，請稍後再試");
      }
    });
  });
  listEl.querySelector(".js-food-open-only")?.addEventListener("click", () => {
    openOnlyFilter = !openOnlyFilter;
    renderPlaceList(listEl, data);
  });
  listEl.querySelector(".js-food-map-toggle")?.addEventListener("click", () => {
    showFoodMap = !showFoodMap;
    renderPlaceList(listEl, data);
  });
  if (!showFoodMap) destroyFoodMap();
  if (showFoodMap && window.L) {
    const mapEl = listEl.querySelector("#food-leaflet-map");
    if (mapEl) {
      destroyFoodMap();
      const centerLat = currentAnchor.lat ?? state.userLat;
      const centerLon = currentAnchor.lon ?? state.userLon;
      const m = window.L.map(mapEl, { zoomControl: true }).setView([centerLat, centerLon], 16);
      foodMapInstance = m;
      const tileUrl =
        state.mapLayer === "osm"
          ? "https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png"
          : "https://wmts.nlsc.gov.tw/wmts/EMAP/default/GoogleMapsCompatible/{z}/{y}/{x}";
      const tileAttr = state.mapLayer === "osm" ? "© OpenStreetMap © CARTO" : "© 內政部國土測繪中心";
      window.L.tileLayer(tileUrl, { maxZoom: 19, attribution: tileAttr }).addTo(m);
      window.L.circleMarker([centerLat, centerLon], {
        radius: 8,
        color: "#ffffff",
        weight: 2,
        fillColor: "#2563eb",
        fillOpacity: 0.95,
      })
        .addTo(m)
        .bindPopup("📍 搜尋基準點");

      const bounds = [[centerLat, centerLon]];
      shown.forEach((r, idx) => {
        const p = r.place;
        if (p.lat == null || p.lon == null) return;
        bounds.push([p.lat, p.lon]);
        const isOsm = Boolean(p.osm_supplement || p.source === "osm_preview");
        const marker = window.L.circleMarker([p.lat, p.lon], {
          radius: 7,
          color: "#ffffff",
          weight: 2,
          fillColor: isOsm ? "#ea580c" : "#0b8f83",
          fillOpacity: 0.92,
        }).addTo(m);
        const popHtml = `
          <div style="min-width:170px;">
            <div style="font-weight:800;font-size:13.5px;">${escapeHtml(p.name)}</div>
            <div style="font-size:12px;color:#475569;margin:3px 0;">
              🚶 ${walkText(p).min} 分（${walkText(p).metres}）${p.rating ? `・⭐ ${p.rating}` : isOsm ? "・OSM" : ""}
            </div>
            <div style="display:flex;gap:6px;margin-top:6px;">
              <button class="btn btn-primary btn-sm js-map-analyze" data-idx="${idx}" type="button">✨ 分析</button>
              <a class="btn btn-dark btn-sm" href="${buildWalkNavUrl(p.lat, p.lon, p.name)}" target="_blank" rel="noopener">🧭 導航</a>
            </div>
          </div>
        `;
        marker.bindPopup(popHtml);
        marker.on("popupopen", (ev) => {
          ev.popup.getElement()?.querySelector(".js-map-analyze")?.addEventListener("click", () => {
            openPlaceAnalysisModal(p, false);
          });
        });
      });
      if (bounds.length > 1) {
        m.fitBounds(bounds, { padding: [26, 26], maxZoom: 17 });
      }
      setTimeout(() => {
        if (foodMapInstance === m) m.invalidateSize();
      }, 150);
    }
  }
  listEl.querySelector(".js-food-fold-mall")?.addEventListener("click", () => {
    foldMallAddress = !foldMallAddress;
    renderPlaceList(listEl, data);
  });
  listEl.querySelectorAll(".js-food-lucky").forEach((btn) => {
    btn.addEventListener("click", () => {
      const pool = shownAll.filter((r) => r.info.state !== "closed" && !r.eatenRecently && !luckyUnsafe(r.place));
      // Shops Google lists (it drops permanently closed ones) before free-map extras, which may be stale
      const verified = pool.filter((r) => !isFreeMapOnly(r.place));
      const candidates = verified.length ? verified : pool;
      if (!candidates.length) {
        showToast("目前沒有適合抽的店（已排除休息中、可能歇業和最近吃過的），試著放寬條件！");
        return;
      }
      const others = candidates.filter((r) => placeKey(r.place) !== luckyPickKey);
      const pick = (others.length ? others : candidates)[Math.floor(Math.random() * (others.length ? others.length : candidates.length))];
      luckyPickKey = placeKey(pick.place);
      renderPlaceList(listEl, data);
      showToast(`🎲 抽中「${pick.place.name}」！`);
    });
  });
  listEl.querySelector(".js-food-sort")?.addEventListener("change", (e) => {
    currentSort = e.target.value;
    try {
      localStorage.setItem(SORT_KEY, currentSort);
    } catch {
      /* not remembered */
    }
    renderPlaceList(listEl, data); // re-order only: no new search, no API calls
  });
  listEl.querySelector(".js-food-others")?.addEventListener("click", () => {
    showOtherPlaces = !showOtherPlaces;
    renderPlaceList(listEl, data);
  });
  listEl.querySelectorAll(".js-analyze-place").forEach((btn) => {
    btn.addEventListener("click", () => {
      const place = lastPlaces[Number(btn.dataset.idx)];
      if (place) openPlaceAnalysisModal(place, false);
    });
  });
  listEl.querySelectorAll(".js-food-expand").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = placeKey(lastPlaces[Number(btn.dataset.idx)]);
      const open = !expandedCards.has(key);
      if (open) expandedCards.add(key);
      else expandedCards.delete(key);
      btn.closest(".food-card").classList.toggle("is-expanded", open);
      btn.setAttribute("aria-expanded", String(open));
      btn.textContent = open ? "收合" : "更多";
    });
  });
  listEl.querySelectorAll(".js-mark-closed").forEach((btn) => {
    btn.addEventListener("click", () => {
      const place = lastPlaces[Number(btn.dataset.idx)];
      if (!place) return;
      setMarkedClosed(place, true);
      showToast(`已隱藏「${place.name}」，按錯可在「收藏」裡復原`, 4000);
      renderPlaceList(listEl, data);
      updatePersonalBar();
    });
  });
  listEl.querySelector(".js-food-closed-list")?.addEventListener("click", () => openPersonalPanel({ toClosed: true }));
  listEl.querySelectorAll(".js-fav-place").forEach((btn) => {
    btn.addEventListener("click", () => {
      const place = lastPlaces[Number(btn.dataset.idx)];
      if (!place) return;
      const nowFav = toggleFavorite(place);
      showToast(nowFav ? `已收藏「${place.name}」` : `已取消收藏「${place.name}」`);
      renderPlaceList(listEl, data);
      updatePersonalBar();
    });
  });
  listEl.querySelectorAll(".js-ate-place").forEach((btn) => {
    btn.addEventListener("click", () => {
      const place = lastPlaces[Number(btn.dataset.idx)];
      if (!place) return;
      if (daysSince(lastEatenAt(place)) === 0) {
        unmarkEaten(place);
        showToast(`已取消「${place.name}」的吃過紀錄`);
      } else {
        markEaten(place);
        showToast(`已記下吃過「${place.name}」，接下來一週會排後面，讓推薦有變化`);
      }
      renderPlaceList(listEl, data);
      updatePersonalBar();
    });
  });
}

// ---- ★ 收藏 / 🍽️ 吃過 panel: all local, no API calls ----
function distanceText(p) {
  const lat0 = state.userLat;
  const lon0 = state.userLon;
  const dy = (p.lat - lat0) * 111320;
  const dx = (p.lon - lon0) * 111320 * Math.cos((lat0 * Math.PI) / 180);
  const d = Math.round(Math.hypot(dx, dy));
  return d >= 1000 ? `${(d / 1000).toFixed(1)}km` : `${d}m`;
}

function updatePersonalBar() {
  const bar = document.getElementById("food-personal-bar");
  if (!bar) return;
  const favs = getFavorites().length;
  const eaten = getEatenHistory().length;
  bar.textContent = `★ 收藏 ${favs}`;
  bar.setAttribute("aria-label", `我的收藏 ${favs} 家、吃過 ${eaten} 家`);
}

/** Opening status for a saved shop: fresh hours from the current list if it is there. */
function savedOpenBadge(p) {
  const live = (lastListData?.places || []).find((x) => placeKey(x) === p.key);
  const info = openInfo({ hours: live?.hours || p.hours || null, open_now: live?.open_now ?? null }, taipeiMinuteOfWeek());
  if (!info.label) return "";
  return `<span class="open-badge ${OPEN_BADGE_CLASS[info.state] || ""}">${escapeHtml(info.label)}</span>`;
}

function personalRowHtml(p, idx, kind, extra) {
  const note = getPlaceNote(p);
  const noteBits = [];
  if (note?.avoid) noteBits.push("🚫 不再回訪");
  if (note?.text) noteBits.push(`📝 ${escapeHtml(note.text)}`);
  return `
    <div class="card food-card">
      <div class="food-card-title"><span class="food-card-name">${escapeHtml(p.name)}</span>${savedOpenBadge(p)}</div>
      <div class="food-facts">
        ${p.rating != null ? `<span class="food-fact">⭐ ${Number(p.rating).toFixed(1)}</span><span class="food-dot">・</span>` : ""}
        <span class="food-fact">📍 ${escapeHtml(distanceFromLabel())} ${distanceText(p)}</span>
        ${extra ? `<span class="food-dot">・</span><span class="food-fact">${escapeHtml(extra)}</span>` : ""}
      </div>
      ${closureWarningHtml(extrasCache.get(placeKey(p))?.closure_flag)}
      ${noteBits.length ? `<div class="food-personal-note ${note?.avoid ? "is-avoid" : ""}">${noteBits.join("・")}</div>` : ""}
      <div class="food-card-actions">
        <a class="btn btn-dark btn-sm" href="${buildWalkNavUrl(p.lat, p.lon, p.name)}" target="_blank" rel="noopener">🧭 導航</a>
        <button class="btn btn-outline btn-sm js-personal-analyze" data-kind="${kind}" data-idx="${idx}" type="button">✨ 分析</button>
        <button class="btn btn-soft btn-sm js-personal-remove" data-kind="${kind}" data-idx="${idx}" type="button">✕ 移除</button>
      </div>
    </div>`;
}

function openPersonalPanel({ toClosed = false } = {}) {
  const modal = document.getElementById("food-modal");
  const bodyEl = document.getElementById("food-modal-body");
  const PANEL_TITLE = "★ 我的收藏與吃過紀錄";
  document.getElementById("food-modal-sub").textContent = getSignedInUser()
    ? "已登入 Google，會同步到你的其他裝置"
    : "存在這支手機；到設定頁登入 Google 可同步到其他裝置";

  const render = () => {
    const favs = getFavorites();
    const eaten = getEatenHistory().slice(0, 20);
    const closed = getMarkedClosed();
    bodyEl.innerHTML = `
      <div class="new-shop-section-title">★ 收藏（${favs.length}）</div>
      ${favs.length ? favs.map((p, i) => personalRowHtml(p, i, "fav", "")).join("") : '<div class="meta-line">在店家卡片按「☆」就會出現在這裡。</div>'}
      <div class="new-shop-section-title" style="margin-top:12px;">🍽️ 最近吃過（${eaten.length}）</div>
      ${eaten.length ? eaten.map((p, i) => personalRowHtml(p, i, "eaten", daysSince(p.at) === 0 ? "今天" : `${daysSince(p.at)} 天前`)).join("") : '<div class="meta-line">在店家卡片按「更多」→「記錄吃過」，接下來一週會排在後面，推薦比較有變化。</div>'}
      ${
        closed.length
          ? `<div id="food-closed-section" class="new-shop-section-title" style="margin-top:12px;">🚪 你標記倒閉的店（${closed.length}）</div>
             ${closed.map((c) => `<div class="food-closed-row"><span>${escapeHtml(c.name)}</span><button class="btn btn-soft btn-sm js-unmark-closed" data-key="${escapeHtml(c.key)}" type="button">復原</button></div>`).join("")}`
          : ""
      }
    `;
    bodyEl.querySelectorAll(".js-unmark-closed").forEach((btn) => {
      btn.addEventListener("click", () => {
        unmarkClosed(btn.dataset.key);
        render();
        if (lastListData) renderPlaceList(document.getElementById("food-results"), lastListData);
      });
    });
    const listOf = (kind) => (kind === "fav" ? favs : eaten);
    bodyEl.querySelectorAll(".js-personal-analyze").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = listOf(btn.dataset.kind)[Number(btn.dataset.idx)];
        if (p) openPlaceAnalysisModal(p, false);
      });
    });
    bodyEl.querySelectorAll(".js-personal-remove").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = listOf(btn.dataset.kind)[Number(btn.dataset.idx)];
        if (!p) return;
        if (btn.dataset.kind === "fav") toggleFavorite(p);
        else unmarkEaten(p);
        render();
        updatePersonalBar();
        if (lastListData) renderPlaceList(document.getElementById("food-results"), lastListData);
      });
    });
  };
  document.getElementById("food-modal-title").textContent = PANEL_TITLE;
  render();
  modal.classList.add("open");
  if (toClosed) document.getElementById("food-closed-section")?.scrollIntoView({ block: "start" });
  // Mark saved shops that have since closed (free lookup, no paid API)
  fetchExtras([...getFavorites(), ...getEatenHistory().slice(0, 20)], null).then((got) => {
    const stillOpen = modal.classList.contains("open") && document.getElementById("food-modal-title").textContent === PANEL_TITLE;
    if (got && stillOpen) render();
  });
}

/** Current search anchor with GPS resolved to coordinates (used by the new-shops panel). */
export function getFoodAnchor() {
  return {
    label: (currentAnchor.label || "目前位置").replace(/^[^\p{L}\p{N}]+/u, "").trim() || "目前位置",
    lat: currentAnchor.lat ?? state.userLat,
    lon: currentAnchor.lon ?? state.userLon,
  };
}

// Hand the shop to the user's own Gemini App (their subscription can search the web).
// No API call: we only copy a prompt and open the app; the user pastes and sends it.
function buildGeminiAppPrompt(res, place) {
  const name = res.name || place.name || "";
  const address = res.address || place.address || "";
  const reviews = (res.recent_reviews || [])
    .filter((r) => r.text)
    .slice(0, 5)
    .map((r) => `- ${r.relative_time || ""} ★${r.rating ?? "?"}：${String(r.text).slice(0, 150)}`)
    .join("\n");
  return [
    `請上網搜尋台灣餐廳「${name}」（地址：${address || "台灣"}）近 12 個月的食記、評論與菜單（痞客邦、愛食記、Dcard、PTT、Threads 等），用繁體中文整理：`,
    "1. 目前是否正常營業，有沒有搬家、改名或停業消息",
    "2. 必點菜色 3～5 道（附大約價格、推薦原因、最近一次被提到的時間；只在舊資料出現的請註明可能已停售）",
    "3. 每人價位區間、付款方式、低消或服務費",
    "4. 低分評論最常抱怨的原因，以及近半年是否仍有人提到",
    "5. 排隊、公休、份量等注意事項",
    "請附上參考來源連結。",
    reviews ? `\n參考：Google 最新評論片段\n${reviews}` : "",
  ]
    .filter(Boolean)
    .join("\n");
}

/** What the dish list is based on, so a handful of sources is not mistaken for a consensus. */
function dishBasisText(ai) {
  const bits = [];
  if (ai.review_text_count) bits.push(`${ai.review_text_count} 則 Google 評論`);
  if (ai.article_count) bits.push(`${ai.article_count} 篇網路食記`);
  if (!bits.length || ai.review_text_count == null) return "AI 整理自評論與食記，僅供參考。";
  return `依 ${bits.join("、")}整理；Google 每家店最多只提供 5 則評論。2 處以上提到才標「必點」。`;
}

function buildShareText(res, place) {
  const name = res.name || place.name || "";
  const ai = res.ai_analysis || null;
  const rating = place.rating != null ? `⭐ ${Number(place.rating).toFixed(1)}` : "";
  const walk = place.walk_min != null ? `🚶 約 ${place.walk_min} 分` : "";
  const meta = [rating, walk].filter(Boolean).join("・");
  const priceRange = ai?.price_range_twd || res.place_details?.price_hint || place.price_hint || "";
  const dishes = (ai?.recommended_dishes || [])
    .slice(0, 3)
    .map((d) => `${d.name}${d.price_hint ? `（${d.price_hint}）` : ""}`)
    .join("、");
  const lines = [`🍽️ ${name}${meta ? `（${meta}）` : ""}`];
  if (priceRange) lines.push(`💰 價位：${priceRange}`);
  if (dishes) lines.push(`👍 推薦：${dishes}`);
  const addr = res.address || place.address;
  if (addr) lines.push(`📍 ${addr}`);
  const mapUrl = safeHttpUrl(res.google_maps_url || place.google_maps_url);
  if (mapUrl) lines.push(mapUrl);
  return lines.join("\n");
}

async function openInGeminiApp(res, place) {
  const text = buildGeminiAppPrompt(res, place);
  let copied = false;
  try {
    await navigator.clipboard.writeText(text);
    copied = true;
  } catch {
    copied = false;
  }
  if (copied) {
    showToast("已複製提示詞，到 Gemini 貼上並送出即可");
    window.open("https://gemini.google.com/app", "_blank", "noopener");
  } else {
    window.prompt("無法自動複製，請長按全選後複製，再到 Gemini 貼上：", text);
  }
}

let analysisSeq = 0;

export async function openPlaceAnalysisModal(place, forceRefresh) {
  const seq = ++analysisSeq;
  const modal = document.getElementById("food-modal");
  const titleEl = document.getElementById("food-modal-title");
  const subEl = document.getElementById("food-modal-sub");
  const bodyEl = document.getElementById("food-modal-body");

  titleEl.textContent = place.name;
  subEl.textContent = place.address || "載入現況驗證與食記分析...";
  bodyEl.innerHTML = `
    <div class="skeleton"></div>
    <div class="meta-line" style="text-align:center;">正在檢查 Google 最新評論日期＋聯網搜尋近期食記與推薦菜色...</div>
    <div class="skeleton"></div>
  `;
  modal.classList.add("open");

  try {
    const res = await apiFetch("/api/food/analyze", {
      method: "POST",
      body: JSON.stringify({
        place_id: place.place_id,
        name: place.name,
        address: place.address,
        lat: place.lat,
        lon: place.lon,
        force_refresh: forceRefresh,
        defer_if_quota: true,
      }),
    });
    // A slow answer for a shop the user already left (another shop or panel is open now)
    if (!isCurrentAnalysis(seq, place)) return;

    const sig = res.existence_signal || {};
    const ai = res.ai_analysis || null;
    const reviews = res.recent_reviews || [];
    const details = res.place_details || {};
    const verdict = sig.final_verdict || "warning";
    const verdictIcon = verdict === "verified" ? "🟢" : verdict === "closed_risk" ? "🔴" : "🟡";

    const cooldownNote = res.cooldown_active
      ? "（10 分鐘內已查證過，先顯示快取結果）"
      : res.cached
      ? "（已讀 7 日快取）"
      : "";
    subEl.textContent = `${res.address || place.address || ""}${cooldownNote}`;

    let html = `
      <div class="status-banner ${escapeHtml(verdict)}">
        <div>${verdictIcon} <strong>${escapeHtml(sig.label || "現況確認")}</strong></div>
        ${ai?.existence_summary ? `<div style="margin-top:4px;font-weight:500;">${escapeHtml(ai.existence_summary)}</div>` : ""}
      </div>
    `;

    const closure = sig.review_closure;
    if (closure?.evidence?.length) {
      const heading = closure.superseded
        ? "較早的評論曾提到歇業／搬遷，但之後的評論沒有再提，可能已恢復營業"
        : "評論中提到歇業／搬遷／暫停營業的內容";
      html += `
        <div class="closure-evidence ${closure.superseded ? "is-superseded" : closure.level === "closed" ? "is-closed" : ""}">
          <div class="closure-evidence-title">🔎 ${escapeHtml(heading)}</div>
          ${closure.evidence
            .map(
              (e) => `
            <div class="closure-evidence-item">
              <span class="closure-evidence-when">${e.days_ago != null ? `${e.days_ago} 天前` : "近期"}${e.rating != null ? `・★${escapeHtml(e.rating)}` : ""}</span>
              「…${escapeHtml(e.snippet)}…」
            </div>
          `
            )
            .join("")}
          <div class="closure-evidence-note">依最新 ${closure.checked_reviews} 則 Google 評論的關鍵字判斷，僅供參考。</div>
        </div>
      `;
    }

    // Remember the result on the list card so warnings / dishes show without reopening
    if (place.place_id && lastListData) {
      const target = (lastListData.places || []).find((p) => p.place_id === place.place_id);
      if (target) {
        const before = JSON.stringify([target.closure_flag || null, target.dish_note || null]);
        target.closure_flag = res.closure_flag || undefined;
        if (res.dish_note) target.dish_note = res.dish_note; // keep an older note if this run had none
        if (JSON.stringify([target.closure_flag || null, target.dish_note || null]) !== before) {
          renderPlaceList(document.getElementById("food-results"), lastListData);
        }
      }
    }

    const priceRange = ai?.price_range_twd || details.price_hint || place.price_hint;
    if (priceRange || ai?.price_notes) {
      html += `
        <div class="card" style="padding:11px 12px;">
          <div style="font-weight:700;">💰 價格區間與消費提醒</div>
          ${priceRange ? `<div style="font-size:16px;font-weight:800;color:var(--brand-dark);margin-top:4px;">${escapeHtml(priceRange)}</div>` : ""}
          ${ai?.price_notes ? `<div class="meta-line">${escapeHtml(ai.price_notes)}</div>` : ""}
        </div>
      `;
    }

    if (ai?.recommended_dishes?.length) {
      html += `
        <div class="card" style="padding:11px 12px;">
          <div style="font-weight:700;">🍽️ 推薦菜色</div>
          <div class="meta-line">${escapeHtml(dishBasisText(ai))}</div>
          ${ai.recommended_dishes
            .map(
              (d) => `
            <div class="dish-item ${d.possibly_discontinued === true ? "is-stale" : ""}">
              <div class="dish-head">
                <span>${escapeHtml(d.name)}${dishMentions(d) == null ? "" : ` <span class="dish-level ${dishMentions(d) >= 2 ? "is-top" : ""}">${dishLevel(d)}</span>`}</span>
                ${d.price_hint ? `<span class="price-tag">${escapeHtml(d.price_hint)}</span>` : ""}
              </div>
              ${d.reason ? `<div class="meta-line">${escapeHtml(d.reason)}</div>` : ""}
              ${dishEvidenceText(d) ? `<div class="dish-recency">📎 ${escapeHtml(dishEvidenceText(d))}</div>` : ""}
              ${
                d.possibly_discontinued === true
                  ? `<div class="dish-recency is-stale">⚠️ 只在較舊的食記出現${d.last_mentioned ? `（最近：${escapeHtml(d.last_mentioned)}）` : ""}，可能已停售</div>`
                  : d.last_mentioned
                  ? `<div class="dish-recency">🕒 最近被提到：${escapeHtml(d.last_mentioned)}</div>`
                  : ""
              }
            </div>
          `
            )
            .join("")}
        </div>
      `;
    } else if (!res.gemini_configured) {
      html += `
        <div class="food-source-note">AI 必點與價格整理目前未啟用，可以點下方「開 Google Maps」看評論與菜單照片。</div>
      `;
    }

    if (ai?.complaints?.length) {
      // Google's API has no 5★–1★ breakdown, so show WHY people rated low and WHEN,
      // plus whether it still comes up recently (old staff issues may be long fixed)
      html += `
        <div class="card complaints-card">
          <div style="font-weight:700;">👎 低分評論常見原因</div>
          ${ai.complaints
            .map((c) => {
              const badge =
                c.still_recent === true
                  ? '<span class="complaint-badge is-recent">近期仍有人提</span>'
                  : c.still_recent === false
                  ? '<span class="complaint-badge is-old">近期少見・可能已改善</span>'
                  : "";
              return `
            <div class="complaint-item">
              <div class="complaint-head"><strong>${escapeHtml(c.issue)}</strong>${badge}</div>
              <div class="meta-line">🕒 ${escapeHtml(c.period)}${c.note ? `・${escapeHtml(c.note)}` : ""}</div>
            </div>`;
            })
            .join("")}
          <div class="meta-line" style="font-size:11.5px;">由 AI 依網路評論與食記整理，僅供參考。</div>
        </div>
      `;
    }

    if (ai?.watchouts?.length) {
      html += `
        <div class="status-banner warning">
          <strong>⚠️ 注意事項／近期雷點</strong>
          <ul style="margin:6px 0 0 18px;padding:0;">
            ${ai.watchouts.map((w) => `<li>${escapeHtml(w)}</li>`).join("")}
          </ul>
        </div>
      `;
    }

    if (ai?.recent_review_digest) {
      html += `
        <div class="card" style="padding:11px 12px;">
          <div style="font-weight:700;">📝 近期網路食記與評價摘要</div>
          <div style="font-size:13.5px;margin-top:4px;">${escapeHtml(ai.recent_review_digest)}</div>
        </div>
      `;
    }

    if (reviews.length) {
      html += `
        <div class="card" style="padding:11px 12px;">
          <div style="font-weight:700;margin-bottom:6px;">⭐ Google 最新評論（依時間由新到舊）</div>
          ${reviews
            .map(
              (r) => `
            <div style="border-top:1px solid var(--border);padding:8px 0;">
              <div style="display:flex;justify-content:space-between;font-size:12.5px;font-weight:700;">
                <span>${escapeHtml(r.author)}（★${escapeHtml(r.rating ?? "-")}）</span>
                <span style="color:var(--text-muted);">${escapeHtml(r.relative_time || r.publish_time?.slice(0, 10) || "")}</span>
              </div>
              <div style="font-size:13px;margin-top:3px;">${escapeHtml(r.text || "（僅評分無文字）")}</div>
            </div>
          `
            )
            .join("")}
        </div>
      `;
    }

    if (res.sources?.length) {
      html += `
        <div>
          <div class="meta-line" style="margin-bottom:4px;">🔗 AI 搜尋參考網路文章與來源</div>
          <div style="display:flex;flex-wrap:wrap;gap:6px;">
            ${res.sources
              .map(
                (s) =>
                  `<a class="chip" style="text-decoration:none;" href="${escapeHtml(safeHttpUrl(s.uri))}" target="_blank" rel="noopener">↗ ${s.site ? `<strong>${escapeHtml(s.site)}</strong>｜` : ""}${escapeHtml(s.title)}</a>`
              )
              .join("")}
          </div>
        </div>
      `;
    }

    if (ai?.analysis_mode === "reviews_only") {
      html += `<div class="meta-line">ℹ️ AI 只依 Google 店家資訊與最新評論整理（這次沒找到網路食記），資訊可能較少。</div>`;
    } else if (ai?.analysis_mode === "web_articles") {
      html += `<div class="meta-line">ℹ️ AI 依 Google 評論與 ${Number(ai.article_count) || 0} 篇網路食記摘要整理（免費搜尋，只看摘要片段）。</div>`;
    }

    if (res.places_error || res.gemini_error) {
      html += `<div class="status-banner warning">${escapeHtml(res.places_error || res.gemini_error)}</div>`;
    }

    const savedNote = getPlaceNote(place);
    html += `<div id="food-extra-card">${extraCardHtml(extrasCache.get(placeKey(place)))}</div>`;
    html += `
      <div class="card note-editor-card" style="padding:11px 12px;">
        <div style="font-weight:700;">📝 我的個人筆記${getSignedInUser() ? "（會同步到你的其他裝置）" : "（存在這支手機）"}</div>
        <div class="search-box" style="padding:6px 10px;">
          <input id="place-note-input" type="text" maxlength="120" value="${escapeHtml(savedNote?.text || "")}" placeholder="記一句心得，例：排骨必點、湯偏鹹" />
        </div>
        <div class="note-editor-row">
          <label class="note-avoid-label"><input id="place-note-avoid" type="checkbox" ${savedNote?.avoid ? "checked" : ""} /> 🚫 標記為不再回訪</label>
          <button id="btn-save-place-note" class="btn btn-soft btn-sm" type="button">💾 儲存筆記</button>
        </div>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <a class="btn btn-primary" style="flex:1;" href="${escapeHtml(safeHttpUrl(res.google_maps_url))}" target="_blank" rel="noopener">🗺️ 開 Google Maps 看最新排序評論</a>
        <a class="btn btn-dark" href="${buildWalkNavUrl(res.lat ?? place.lat, res.lon ?? place.lon, res.name)}" target="_blank" rel="noopener">🧭 導航</a>
        <button id="btn-force-refresh-food" class="btn btn-outline" type="button">↻ 重新查證</button>
      </div>
      ${
        place.place_id || res.place_id
          ? `<a class="btn btn-outline" href="https://search.google.com/local/reviews?placeid=${encodeURIComponent(res.place_id || place.place_id)}" target="_blank" rel="noopener">⭐ 看全部 Google 評論（免費，開 Google 頁面）</a>`
          : ""
      }
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button id="btn-share-food" class="btn btn-outline" style="flex:1;" type="button">📋 複製分享給朋友</button>
        <button id="btn-gemini-app" class="btn btn-outline" style="flex:1;" type="button">✨ 用 Gemini App 深入分析</button>
      </div>
    `;

    bodyEl.innerHTML = html;
    if (!extrasCache.has(placeKey(place)) || extrasCache.get(placeKey(place))._partial) {
      const center = place.lat != null ? { lat: place.lat, lon: place.lon, radius: 300 } : null;
      fetchExtras([place], center).then(() => {
        const box = bodyEl.querySelector("#food-extra-card");
        if (box) box.innerHTML = extraCardHtml(extrasCache.get(placeKey(place)));
      });
    }
    bodyEl.querySelector("#btn-save-place-note")?.addEventListener("click", () => {
      const text = bodyEl.querySelector("#place-note-input")?.value || "";
      const avoid = Boolean(bodyEl.querySelector("#place-note-avoid")?.checked);
      const saved = setPlaceNote(place, { text, avoid });
      showToast(saved ? "已儲存個人筆記" : "已清除個人筆記");
      if (lastListData) renderPlaceList(document.getElementById("food-results"), lastListData);
    });
    bodyEl.querySelector("#btn-share-food")?.addEventListener("click", async () => {
      const text = buildShareText(res, place);
      try {
        await navigator.clipboard.writeText(text);
        showToast("已複製餐廳推薦卡片，可直接貼進 LINE！");
      } catch {
        window.prompt("請長按全選後複製分享：", text);
      }
    });
    bodyEl.querySelector("#btn-force-refresh-food")?.addEventListener("click", () => {
      showToast("正在重新聯網查證...");
      openPlaceAnalysisModal(place, true);
    });
    bodyEl.querySelector("#btn-gemini-app")?.addEventListener("click", () => openInGeminiApp(res, place));
  } catch (err) {
    if (!isCurrentAnalysis(seq, place)) return;
    bodyEl.innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
  }
}

function isCurrentAnalysis(seq, place) {
  const modal = document.getElementById("food-modal");
  return (
    seq === analysisSeq &&
    modal.classList.contains("open") &&
    document.getElementById("food-modal-title").textContent === place.name
  );
}
