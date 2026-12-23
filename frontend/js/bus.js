/** Point-to-point trip planner controller, saved shortcuts & 20s auto-refresh coordinator */

import {
  apiFetch,
  escapeHtml,
  getSavedCommutes,
  removeCommutePair,
  saveCommutePair,
  showToast,
  state,
} from "./api.js";
import { renderDirectResults, renderMultiModalPlans } from "./bus-plan-render.js";
import {
  clearActiveRoute,
  configureBusRouteDetail,
  getActiveRouteKey,
  getReturnModeFromDetail,
  loadAndRenderRouteDetail,
  openBusRoute,
  renderFavoriteChips,
  searchBusRoutes,
} from "./bus-route-detail.js";
import { iconSvg } from "./icons.js";
import {
  getFreshLocation,
  locationIsDefault,
  locationStatusText,
  pickLocationButtonHtml,
} from "./location.js";
import { currentLocationPreset, pickPlace } from "./place-picker.js";
import { keepPlanOrder } from "./plan-format.js";

export { openBusRoute, renderFavoriteChips, searchBusRoutes };

const CURRENT_LOC_TEXT = "目前位置";

const DEMO_COMMUTES = [
  {
    id: "demo-1",
    demo: true,
    from: { name: "小南門", lat: 25.0378, lon: 121.5072 },
    to: { name: "捷運台北車站", lat: 25.0463, lon: 121.5175 },
  },
  {
    id: "demo-2",
    demo: true,
    from: { name: "板橋車站", lat: 25.0143, lon: 121.4635 },
    to: { name: "捷運市政府站", lat: 25.0412, lon: 121.5652 },
  },
];

let currentMode = "direct"; // "direct" | "route"
let currentTimeMode = "now"; // "now" | "depart" | "arrive"
let refreshTimer = null;
let directSearchSeq = 0;
let onLockMapCb = null;
let onOpenFoodCb = null;

// Plan-result UI state; kept across the 20s silent refresh so cards don't snap shut
let planQueryKey = "";
let planExpansionInitialized = false;
const expandedPlanIds = new Set();
const expandedRouteLists = new Set();

let directFrom = null; // null => use current GPS
let directTo = null; // { name, lat, lon }
let directHasResult = false;
let planOrder = []; // ids of the plans on screen, in order
let planScrollTop = null; // where the plan list was when a route page was opened from it
let currentPriority = "fastest"; // fastest | least_walk | least_transfer | bus_only

// ---- Location status + Home / Work shortcuts (saved only in this browser) ----
const PLACES_KEY = "twtf_my_places";
const PLACE_KINDS = [
  { kind: "home", iconName: "home", go: "回家", noun: "家" },
  { kind: "work", iconName: "briefcase", go: "去公司", noun: "公司" },
];

function isCurrentLocToken(val) {
  return !val || val === CURRENT_LOC_TEXT || val === "📍 目前位置";
}

function loadMyPlaces() {
  try {
    const raw = JSON.parse(localStorage.getItem(PLACES_KEY) || "{}");
    return raw && typeof raw === "object" ? raw : {};
  } catch {
    return {};
  }
}

function saveMyPlaces(places) {
  try {
    localStorage.setItem(PLACES_KEY, JSON.stringify(places));
    return JSON.parse(localStorage.getItem(PLACES_KEY) || "{}") !== null;
  } catch {
    showToast("這個瀏覽器無法儲存常用地點（可能是無痕模式）");
    return false;
  }
}

function renderFromStatus() {
  const el = document.getElementById("direct-from-status");
  if (!el) return;
  if (directFrom) {
    el.textContent = "";
    el.className = "loc-status";
    return;
  }
  el.innerHTML = `${escapeHtml(locationStatusText())} ${pickLocationButtonHtml()}`;
  el.className = `loc-status ${locationIsDefault() ? "is-warn" : ""}`;
}

function renderPlaceShortcuts() {
  const row = document.getElementById("direct-place-shortcuts");
  if (!row) return;
  const mine = loadMyPlaces();
  row.innerHTML = PLACE_KINDS.map(({ kind, iconName, go, noun }) => {
    const p = mine[kind];
    const ico = iconSvg(iconName, 14);
    if (!p) {
      return `<button class="place-chip is-unset js-set-place" data-kind="${kind}" type="button">${ico}<span>設定${noun}</span></button>`;
    }
    return `<span class="place-chip-wrap">
        <button class="place-chip js-go-place" data-kind="${kind}" type="button" title="從目前位置規劃到${escapeHtml(p.name)}">${ico}<span>${go}</span></button>
        <button class="place-chip-edit js-clear-place" data-kind="${kind}" type="button" aria-label="重新設定${noun}">✎</button>
      </span>`;
  }).join("");

  row.querySelectorAll(".js-go-place").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = loadMyPlaces()[btn.dataset.kind];
      if (!p) return;
      directFrom = null;
      directTo = { name: p.name, lat: p.lat, lon: p.lon };
      document.getElementById("direct-from-input").value = CURRENT_LOC_TEXT;
      document.getElementById("direct-to-input").value = p.name;
      renderFromStatus();
      runDirectSearch(false, true);
    });
  });
  row.querySelectorAll(".js-set-place").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const meta = PLACE_KINDS.find((k) => k.kind === btn.dataset.kind);
      const presets = [
        currentLocationPreset(locationIsDefault()),
        directTo ? { icon: "📍", ...directTo, label: `目前終點：${directTo.name}` } : null,
      ].filter(Boolean);
      const picked = await pickPlace({
        title: `設定${meta.noun}`,
        subtitle: "搜尋地址、站名或大樓名稱，點選結果就會存起來",
        placeholder: meta.kind === "home" ? "例：深坑國小、北深路三段 100 號" : "例：捷運西門站、中華路一段 100 號",
        presets,
      });
      if (!picked) return;
      const name = picked.name === "目前位置" ? `${meta.noun}（目前位置）` : picked.name;
      const mine2 = loadMyPlaces();
      mine2[meta.kind] = { name, lat: picked.lat, lon: picked.lon };
      if (!saveMyPlaces(mine2)) return;
      showToast(`已把「${name}」設為${meta.noun}`);
      renderPlaceShortcuts();
    });
  });
  row.querySelectorAll(".js-clear-place").forEach((btn) => {
    btn.addEventListener("click", () => {
      const meta = PLACE_KINDS.find((k) => k.kind === btn.dataset.kind);
      const mine2 = loadMyPlaces();
      delete mine2[meta.kind];
      saveMyPlaces(mine2);
      showToast(`已清除${meta.noun}，可重新設定`);
      renderPlaceShortcuts();
    });
  });
}

function startRouteAutoRefreshTimer() {
  stopBusAutoRefresh();
  refreshTimer = setInterval(() => {
    if (
      !document.hidden &&
      getActiveRouteKey() &&
      document.getElementById("view-bus")?.classList.contains("active")
    ) {
      loadAndRenderRouteDetail(true, false);
    }
  }, 20000);
}

export function initBusModule({ onLockOnMap, onOpenFood }) {
  onLockMapCb = onLockOnMap;
  onOpenFoodCb = onOpenFood;

  configureBusRouteDetail({
    getCurrentMode: () => currentMode,
    setBusMode,
    startRouteTimer: startRouteAutoRefreshTimer,
    onLockMap: onLockOnMap,
    onOpenFood,
  });

  renderPlaceShortcuts();
  renderFromStatus();
  window.addEventListener("twtf:location", (e) => {
    renderFromStatus();
    const { first, moved } = e.detail || {};
    if (getActiveRouteKey() && (state.hasRealGps || e.detail?.manual) && (first || moved > 100)) {
      loadAndRenderRouteDetail(true, Boolean(first));
    }
    if (e.detail?.manual && !getActiveRouteKey() && !directFrom && directTo) runDirectSearch(false);
  });

  document.querySelectorAll("#bus-mode-switch .mode-btn").forEach((btn) => {
    btn.addEventListener("click", () => setBusMode(btn.dataset.mode));
  });

  const dateInput = document.getElementById("direct-date-input");
  const timeInput = document.getElementById("direct-time-input");
  const pickerRow = document.getElementById("direct-time-picker-row");
  const tomorrowBtn = document.getElementById("direct-time-tomorrow-btn");

  const pad2 = (n) => String(n).padStart(2, "0");
  const initDefaultDateTime = () => {
    if (!dateInput || !timeInput) return;
    const d = new Date(Date.now() + 15 * 60000);
    if (!dateInput.value) {
      dateInput.value = `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
    }
    if (!timeInput.value) {
      timeInput.value = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
    }
  };
  initDefaultDateTime();

  document.querySelectorAll("#direct-time-mode-chips .chip").forEach((ch) => {
    ch.addEventListener("click", () => {
      currentTimeMode = ch.dataset.tmode || "now";
      document.querySelectorAll("#direct-time-mode-chips .chip").forEach((c) => {
        c.classList.toggle("active", c === ch);
      });
      if (pickerRow) {
        pickerRow.style.display = currentTimeMode === "now" ? "none" : "flex";
      }
      if (currentTimeMode !== "now") initDefaultDateTime();
      if (directTo) runDirectSearch(false);
    });
  });

  [dateInput, timeInput].forEach((el) => {
    el?.addEventListener("change", () => {
      if (currentTimeMode !== "now" && directTo) runDirectSearch(false);
    });
  });

  tomorrowBtn?.addEventListener("click", () => {
    const tmr = new Date(Date.now() + 86400000);
    if (dateInput) dateInput.value = `${tmr.getFullYear()}-${pad2(tmr.getMonth() + 1)}-${pad2(tmr.getDate())}`;
    if (timeInput) timeInput.value = "08:30";
    if (directTo) runDirectSearch(false);
  });

  document.querySelectorAll("#direct-priority-chips .chip").forEach((ch) => {
    ch.addEventListener("click", () => {
      currentPriority = ch.dataset.prio || "fastest";
      document.querySelectorAll("#direct-priority-chips .chip").forEach((c) => {
        c.classList.toggle("active", c === ch);
      });
      if (directTo) runDirectSearch(false);
    });
  });

  const input = document.getElementById("bus-route-input");
  const btn = document.getElementById("bus-route-search-btn");
  const backBtn = document.getElementById("bus-back-btn");

  const runSearch = () => searchBusRoutes(input.value.trim());
  btn.addEventListener("click", runSearch);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") runSearch();
  });
  backBtn.addEventListener("click", () => {
    const mode = getReturnModeFromDetail();
    setBusMode(mode);
    // Back to the plan the user was reading, not wherever the route page had scrolled to
    if (mode === "direct" && planScrollTop != null) document.getElementById("view-bus").scrollTop = planScrollTop;
    planScrollTop = null;
  });

  const fromInput = document.getElementById("direct-from-input");
  const toInput = document.getElementById("direct-to-input");
  fromInput.value = CURRENT_LOC_TEXT;

  bindSuggestInput(fromInput, document.getElementById("direct-from-suggest"), (place) => {
    directFrom = place;
    fromInput.value = place.name;
    renderFromStatus();
  });
  bindSuggestInput(toInput, document.getElementById("direct-to-suggest"), (place) => {
    directTo = place;
    toInput.value = place.name;
    runDirectSearch(false, true);
  });
  toInput.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || e.isComposing) return; // Enter while composing Chinese only confirms the word
    toInput.blur(); // closes the suggestions and the phone keyboard
    runDirectSearch(false, true);
  });

  document.getElementById("direct-gps-btn").addEventListener("click", async () => {
    directFrom = null;
    fromInput.value = CURRENT_LOC_TEXT;
    renderFromStatus();
    await getFreshLocation({ maxAgeMs: 0, timeoutMs: 8000 });
    renderFromStatus();
    showToast(`起點已設為目前位置：${locationStatusText()}`);
  });

  document.getElementById("direct-clear-to-btn").addEventListener("click", () => {
    directTo = null;
    toInput.value = "";
    toInput.focus();
  });

  document.getElementById("direct-swap-btn").addEventListener("click", () => {
    const oldFrom = directFrom
      ? { ...directFrom }
      : { name: "目前位置", lat: state.userLat, lon: state.userLon };
    const oldTo = directTo ? { ...directTo } : null;

    directFrom = oldTo;
    fromInput.value = oldTo ? oldTo.name : CURRENT_LOC_TEXT;
    directTo = oldFrom;
    toInput.value = oldFrom.name;
    renderFromStatus();

    if (directTo) runDirectSearch(false);
  });

  document.getElementById("direct-search-btn").addEventListener("click", () => runDirectSearch(false, true));

  document.getElementById("direct-save-btn").addEventListener("click", () => {
    if (!directTo) {
      showToast("請先選擇終點位置");
      return;
    }
    const fromObj = directFrom
      ? { name: directFrom.name, lat: directFrom.lat, lon: directFrom.lon }
      : { name: "目前位置", lat: state.userLat, lon: state.userLon };
    saveCommutePair({
      from: fromObj,
      to: { name: directTo.name, lat: directTo.lat, lon: directTo.lon },
    });
    renderSavedCommutes();
  });

  window.addEventListener("twtf:search-bus", (e) => {
    const q = e.detail?.q || "";
    setBusMode("route");
    input.value = q;
    searchBusRoutes(q);
  });

  window.addEventListener("twtf:plan-direct", (e) => {
    const { from, to } = e.detail || {};
    setBusMode("direct");
    if (from) {
      directFrom = from;
      fromInput.value = from.name;
      renderFromStatus();
    }
    if (to) {
      directTo = to;
      toInput.value = to.name;
    }
    if (directTo) {
      runDirectSearch(false, true);
    } else {
      toInput.focus();
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (document.hidden || !document.getElementById("view-bus")?.classList.contains("active")) return;
    if (getActiveRouteKey()) {
      loadAndRenderRouteDetail(true, false);
    } else if (currentMode === "direct" && currentTimeMode === "now" && directTo && directHasResult) {
      runDirectSearch(true);
    }
  });

  renderSavedCommutes();
  renderFavoriteChips();
  setBusMode("direct");
}

function bindSuggestInput(inputEl, listEl, onPick) {
  let timer = null;
  inputEl.addEventListener("focus", () => {
    if (inputEl === document.getElementById("direct-from-input") && directFrom === null) {
      inputEl.select();
    }
  });

  inputEl.addEventListener("input", () => {
    const q = inputEl.value.trim();
    clearTimeout(timer);
    if (isCurrentLocToken(q)) {
      listEl.classList.remove("open");
      return;
    }
    timer = setTimeout(async () => {
      try {
        const data = await apiFetch(`/api/bus/places/suggest?q=${encodeURIComponent(q)}`);
        let places = data.places || [];
        if (!places.length && q.length >= 2) {
          const geo = await apiFetch(
            `/api/geocode/search?q=${encodeURIComponent(q)}&lat=${state.userLat}&lon=${state.userLon}&autocomplete=1`
          );
          places = (geo.places || []).map((g) => ({
            type: "place",
            name: g.name,
            subtitle: g.address || "地址／店家地點",
            lat: g.lat,
            lon: g.lon,
          }));
        }

        const renderRows = (items, fromExplicitLookup = false) => {
          let html = items
            .map(
              (p, idx) => `
            <div class="suggest-item js-pick-suggest" data-idx="${idx}">
              <div style="min-width:0;">
                <div style="font-weight:700;">${escapeHtml(p.name)}</div>
                <div class="meta-line" style="margin:0;">${escapeHtml(p.subtitle || (p.type === "mrt" ? "捷運站" : "站牌"))}</div>
              </div>
              <span style="color:var(--signal-blue-text);font-size:12px;font-weight:700;">選擇</span>
            </div>
          `
            )
            .join("");

          if (!fromExplicitLookup) {
            const label = items.some((p) => p.type === "place")
              ? `找不到？精準搜尋「${escapeHtml(q)}」`
              : `搜尋「${escapeHtml(q)}」地址或店家名稱`;
            html += `
              <div class="suggest-item js-geo-lookup" style="background:var(--surface-2);">
                <span style="font-weight:700;color:var(--text);">${label}</span>
                <span style="color:var(--signal-blue-text);font-size:12px;font-weight:700;">定位</span>
              </div>
            `;
          }
          listEl.innerHTML = html || `<div class="suggest-item"><span class="meta-line">找不到符合的地點</span></div>`;
          listEl.classList.add("open");

          listEl.querySelectorAll(".js-pick-suggest").forEach((el) => {
            el.addEventListener("mousedown", (ev) => {
              ev.preventDefault();
              const picked = items[Number(el.dataset.idx)];
              if (picked) {
                onPick(picked);
                listEl.classList.remove("open");
              }
            });
          });

          listEl.querySelector(".js-geo-lookup")?.addEventListener("mousedown", async (ev) => {
            ev.preventDefault();
            try {
              const geo = await apiFetch(
                `/api/geocode/search?q=${encodeURIComponent(q)}&lat=${state.userLat}&lon=${state.userLon}`
              );
              const geoItems = (geo.places || []).map((g) => ({
                type: "place",
                name: g.name,
                subtitle: g.address || "地址／店家地點",
                lat: g.lat,
                lon: g.lon,
              }));
              renderRows(geoItems, true);
            } catch {
              listEl.classList.remove("open");
            }
          });
        };

        renderRows(places);
      } catch {
        listEl.classList.remove("open");
      }
    }, 220);
  });

  inputEl.addEventListener("blur", () => {
    setTimeout(() => listEl.classList.remove("open"), 160);
  });
}

export function stopBusAutoRefresh() {
  if (refreshTimer) {
    clearInterval(refreshTimer);
    refreshTimer = null;
  }
}

export function resumeBusAutoRefresh() {
  if (getActiveRouteKey()) {
    loadAndRenderRouteDetail(true, false);
    startRouteAutoRefreshTimer();
  } else if (currentMode === "direct" && currentTimeMode === "now" && directHasResult && directTo) {
    runDirectSearch(true);
    startDirectAutoRefresh();
  }
}

function setBusMode(mode) {
  currentMode = mode;
  stopBusAutoRefresh();
  clearActiveRoute();

  document.querySelectorAll("#bus-mode-switch .mode-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === mode);
  });

  document.getElementById("bus-mode-switch").style.display = "grid";
  document.getElementById("bus-dir-tabs").style.display = "none";
  document.getElementById("bus-back-btn").style.display = "none";
  document.getElementById("bus-detail-pane").style.display = "none";

  if (mode === "direct") {
    document.getElementById("bus-direct-pane").style.display = "";
    document.getElementById("bus-search-pane").style.display = "none";
    document.getElementById("bus-header-title").textContent = "路線規劃";
    document.getElementById("bus-header-sub").textContent = "依推薦程度排序（兼顧時間與轉乘）・同站牌直達公車一次列齊";
    if (directHasResult && directTo) {
      startDirectAutoRefresh();
    }
  } else {
    document.getElementById("bus-direct-pane").style.display = "none";
    document.getElementById("bus-search-pane").style.display = "flex";
    document.getElementById("bus-header-title").textContent = "公車路線查詢";
    document.getElementById("bus-header-sub").textContent = "選路線與方向，自動鎖定正確馬路側站牌";
    renderFavoriteChips();
  }
}

function renderSavedCommutes() {
  const row = document.getElementById("direct-saved-chips");
  if (!row) return;
  const saved = getSavedCommutes();
  const list = saved.length ? saved : DEMO_COMMUTES;

  row.innerHTML = list
    .map(
      (c, idx) => `
      <span class="chip" style="display:inline-flex;align-items:center;gap:6px;">
        <span class="js-run-commute" data-idx="${idx}">${c.demo ? "示範：" : "★ "}${escapeHtml(c.from.name)} → ${escapeHtml(c.to.name)}</span>
        ${!c.demo ? `<span class="js-del-commute" data-id="${escapeHtml(c.id)}" style="color:var(--text-muted);font-weight:800;">✕</span>` : ""}
      </span>
    `
    )
    .join("");

  row.querySelectorAll(".js-run-commute").forEach((el) => {
    el.addEventListener("click", () => {
      const item = list[Number(el.dataset.idx)];
      if (!item) return;
      directFrom = item.from.name === "目前位置" ? null : item.from;
      directTo = item.to;
      document.getElementById("direct-from-input").value = directFrom ? directFrom.name : CURRENT_LOC_TEXT;
      document.getElementById("direct-to-input").value = directTo.name;
      renderFromStatus();
      runDirectSearch(false, true);
    });
  });

  row.querySelectorAll(".js-del-commute").forEach((el) => {
    el.addEventListener("click", (ev) => {
      ev.stopPropagation();
      removeCommutePair(el.dataset.id);
      renderSavedCommutes();
    });
  });
}

// Live re-planning: every 30 s (each run counts toward the 40 per 10 min plan limit),
// and only for 15 minutes after the last search the user started.
const DIRECT_REFRESH_MS = 30000;
const DIRECT_REFRESH_MAX_MS = 15 * 60 * 1000;

function startDirectAutoRefresh() {
  stopBusAutoRefresh();
  if (currentTimeMode !== "now") return;
  const startedAt = Date.now();
  refreshTimer = setInterval(() => {
    if (Date.now() - startedAt > DIRECT_REFRESH_MAX_MS) {
      stopBusAutoRefresh();
      return;
    }
    if (
      !document.hidden &&
      currentMode === "direct" &&
      currentTimeMode === "now" &&
      !getActiveRouteKey() &&
      directTo &&
      document.getElementById("view-bus")?.classList.contains("active")
    ) {
      runDirectSearch(true);
    }
  }, DIRECT_REFRESH_MS);
}

async function resolveTextToPlaceIfNeeded(text) {
  const q = (text || "").trim();
  if (isCurrentLocToken(q)) return null;
  const data = await apiFetch(`/api/bus/places/suggest?q=${encodeURIComponent(q)}`);
  if (data.places?.[0]) return data.places[0];
  const geo = await apiFetch(
    `/api/geocode/search?q=${encodeURIComponent(q)}&lat=${state.userLat}&lon=${state.userLon}`
  );
  return geo.places?.[0] || null;
}

/** Bring the results into view when they start low on the screen (phones: below the whole form). */
function revealResults() {
  const resultsEl = document.getElementById("direct-results");
  const view = document.getElementById("view-bus");
  if (!resultsEl || !view?.classList.contains("active")) return;
  const headerH = view.querySelector(".top-header")?.offsetHeight || 0;
  const offset = resultsEl.getBoundingClientRect().top - view.getBoundingClientRect().top;
  if (offset < view.clientHeight * 0.5) return;
  view.scrollTo({ top: view.scrollTop + offset - headerH - 8, behavior: "smooth" });
}

async function runDirectSearch(silent = false, reveal = false) {
  const seq = ++directSearchSeq;
  const resultsEl = document.getElementById("direct-results");
  const fromInputVal = document.getElementById("direct-from-input").value.trim();
  const toInputVal = document.getElementById("direct-to-input").value.trim();

  if (!silent) {
    // Text typed over an earlier pick wins over that pick
    if (directFrom && fromInputVal !== directFrom.name) directFrom = null;
    if (directTo && toInputVal !== directTo.name) directTo = null;
    if (!directFrom && fromInputVal && !isCurrentLocToken(fromInputVal)) {
      directFrom = await resolveTextToPlaceIfNeeded(fromInputVal);
      if (seq !== directSearchSeq) return;
    }
    if (!directTo && toInputVal) {
      directTo = await resolveTextToPlaceIfNeeded(toInputVal);
      if (seq !== directSearchSeq) return;
      if (directTo) {
        document.getElementById("direct-to-input").value = directTo.name;
      }
    }
  }

  if (!directTo) {
    const msg = toInputVal ? `找不到「${toInputVal}」，請換個關鍵字或從清單選擇` : "請先輸入終點";
    resultsEl.innerHTML = `<div class="empty-state">${escapeHtml(msg)}</div>`;
    showToast(msg);
    if (!silent) document.getElementById("direct-to-input").focus();
    return;
  }

  if (!directFrom && !silent) {
    resultsEl.innerHTML = `<div class="food-loading" role="status">正在取得目前位置…</div>`;
    await getFreshLocation({ maxAgeMs: 60000, timeoutMs: 6000 });
    if (seq !== directSearchSeq) return;
    renderFromStatus();
  }

  const fromLat = directFrom ? directFrom.lat : state.userLat;
  const fromLon = directFrom ? directFrom.lon : state.userLon;
  if (!silent) {
    resultsEl.innerHTML = '<div class="skeleton"></div><div class="skeleton" style="margin-top:8px;"></div>';
    if (reveal) revealResults();
  }

  const dateVal = document.getElementById("direct-date-input")?.value || "";
  const timeVal = document.getElementById("direct-time-input")?.value || "";
  const targetTime = currentTimeMode !== "now" && dateVal && timeVal ? `${dateVal}T${timeVal}` : "";

  const queryKey = `${fromLat},${fromLon}->${directTo.lat},${directTo.lon}|${currentPriority}|${currentTimeMode}|${targetTime}`;
  if (queryKey !== planQueryKey) {
    planQueryKey = queryKey;
    planExpansionInitialized = false;
    expandedPlanIds.clear();
    expandedRouteLists.clear();
  }

  const renderCtx = {
    directFrom,
    directTo,
    expandedPlanIds,
    expandedRouteLists,
    ensureFirstExpanded: (firstId) => {
      if (!planExpansionInitialized && firstId) {
        expandedPlanIds.add(firstId);
        planExpansionInitialized = true;
      }
    },
    onRefresh: () => runDirectSearch(false),
    onOpenRoute: (...args) => {
      planScrollTop = document.getElementById("view-bus").scrollTop;
      openBusRoute(...args);
    },
    onLockMap: onLockMapCb,
    onOpenFood: onOpenFoodCb,
  };

  try {
    const timeQs =
      currentTimeMode !== "now" && targetTime
        ? `&time_mode=${encodeURIComponent(currentTimeMode)}&target_time=${encodeURIComponent(targetTime)}`
        : "";
    const data = await apiFetch(
      `/api/transit/plan?from_lat=${fromLat}&from_lon=${fromLon}&to_lat=${directTo.lat}&to_lon=${directTo.lon}&priority=${encodeURIComponent(currentPriority)}${timeQs}`
    );
    if (seq !== directSearchSeq) return;
    directHasResult = true;
    renderCtx.bestPlanId = data.plans?.[0]?.id;
    if (silent && data.plans) data.plans = keepPlanOrder(data.plans, planOrder);
    planOrder = (data.plans || []).map((p) => p.id);
    if (currentPriority === "bus_only" && !data.service_notice && !(data.plans && data.plans.length)) {
      renderDirectResults(
        {
          poles: data.direct_poles || [],
          total_direct_routes: data.total_direct_routes || 0,
        },
        renderCtx
      );
    } else {
      renderMultiModalPlans(data, renderCtx);
    }
    if (reveal) revealResults();
    if (!silent) startDirectAutoRefresh();
  } catch (err) {
    if (!silent) {
      resultsEl.innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    }
  }
}
