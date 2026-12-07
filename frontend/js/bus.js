/** Point-to-point same-stop multi-bus board, route search, crowd level & 20s auto-refresh */

import {
  apiFetch,
  buildWalkNavUrl,
  crowdBadgeHtml,
  escapeHtml,
  formatDistance,
  etaPillHtml,
  routesWithClosedFold,
  getFavoriteRoutes,
  getSavedCommutes,
  removeCommutePair,
  safeHexColor,
  saveCommutePair,
  showToast,
  state,
  toggleFavoriteRoute,
} from "./api.js";
import { distanceFromLabel, getFreshLocation, locationIsDefault, locationStatusText, pickLocationButtonHtml } from "./location.js";
import { openAlightModal, openBoardingModal, openStopBoardingModal } from "./alerts.js";
import { currentLocationPreset, pickPlace } from "./place-picker.js";
import { THSR_TRANSFER_HINTS } from "./mrt.js";
import { metroLegTitle, metroStationLabel, viaStopsHtml } from "./plan-format.js";

// Route page: past this, walking to the nearest stop is worse than planning a trip there
const FAR_STOP_M = 1500;
const DEFAULT_CHIPS = [
  { route_key: "TPE:15173", name: "912" },
  { route_key: "TPE:16111", name: "307" },
  { route_key: "TPE:10422", name: "617" },
];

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
let returnModeFromDetail = "direct";
let activeRouteKey = null;
let activeGoBack = "0";
let refreshTimer = null;
let directSearchSeq = 0;
let routeSearchSeq = 0;
let routeDetailSeq = 0;
let lastRouteDetailData = null;
let onLockMapCb = null;
let onOpenFoodCb = null;

// Plan-result UI state; kept across the 20s silent refresh so cards don't snap shut
const ROUTES_PREVIEW_COUNT = 8;
let planQueryKey = "";
let planExpansionInitialized = false;
const expandedPlanIds = new Set();
const expandedRouteLists = new Set();

let directFrom = null; // null => use current GPS
let directTo = null; // { name, lat, lon }
let directHasResult = false;
let currentPriority = "fastest"; // fastest | least_walk | least_transfer | bus_only

// ---- Location status + 🏠/🏢 shortcuts (saved only in this browser) ----
const PLACES_KEY = "twtf_my_places";
const PLACE_KINDS = [
  { kind: "home", icon: "🏠", go: "回家", noun: "家" },
  { kind: "work", icon: "🏢", go: "去公司", noun: "公司" },
];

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
  row.innerHTML = PLACE_KINDS.map(({ kind, icon, go, noun }) => {
    const p = mine[kind];
    if (!p) {
      return `<button class="place-chip is-unset js-set-place" data-kind="${kind}" type="button">${icon} 設定${noun}</button>`;
    }
    return `<span class="place-chip-wrap">
        <button class="place-chip js-go-place" data-kind="${kind}" type="button" title="從目前位置規劃到${escapeHtml(p.name)}">${icon} ${go}</button>
        <button class="place-chip-edit js-clear-place" data-kind="${kind}" type="button" aria-label="重新設定${noun}">✎</button>
      </span>`;
  }).join("");

  row.querySelectorAll(".js-go-place").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = loadMyPlaces()[btn.dataset.kind];
      if (!p) return;
      directFrom = null;
      directTo = { name: p.name, lat: p.lat, lon: p.lon };
      document.getElementById("direct-from-input").value = "📍 目前位置";
      document.getElementById("direct-to-input").value = p.name;
      renderFromStatus();
      runDirectSearch(false);
    });
  });
  row.querySelectorAll(".js-set-place").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const meta = PLACE_KINDS.find((k) => k.kind === btn.dataset.kind);
      const presets = [
        currentLocationPreset(locationIsDefault()),
        directTo ? { icon: "🔴", ...directTo, label: `目前終點：${directTo.name}` } : null,
      ].filter(Boolean);
      const picked = await pickPlace({
        title: `${meta.icon} 設定${meta.noun}`,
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

export function initBusModule({ onLockOnMap, onOpenFood }) {
  onLockMapCb = onLockOnMap;
  onOpenFoodCb = onOpenFood;

  renderPlaceShortcuts();
  renderFromStatus();
  window.addEventListener("twtf:location", (e) => {
    renderFromStatus();
    // Route detail open: recompute the nearest correct stop once we know where we are
    const { first, moved } = e.detail || {};
    if (activeRouteKey && (state.hasRealGps || e.detail?.manual) && (first || moved > 100)) {
      loadAndRenderRouteDetail(true, Boolean(first));
    }
    // Picked "my location" while plan results from the default spot are showing: redo them
    if (e.detail?.manual && !activeRouteKey && !directFrom && directTo) runDirectSearch(false);
  });

  // Mode switcher
  const modeBtns = document.querySelectorAll("#bus-mode-switch .mode-btn");
  modeBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      setBusMode(btn.dataset.mode);
    });
  });

  // Departure / arrival time mode switcher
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

  // Priority switcher
  document.querySelectorAll("#direct-priority-chips .chip").forEach((ch) => {
    ch.addEventListener("click", () => {
      currentPriority = ch.dataset.prio || "fastest";
      document.querySelectorAll("#direct-priority-chips .chip").forEach((c) => {
        c.classList.toggle("active", c === ch);
      });
      if (directTo) {
        runDirectSearch(false);
      }
    });
  });

  // Single route search
  const input = document.getElementById("bus-route-input");
  const btn = document.getElementById("bus-route-search-btn");
  const backBtn = document.getElementById("bus-back-btn");

  const runSearch = () => searchBusRoutes(input.value.trim());
  btn.addEventListener("click", runSearch);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") runSearch();
  });
  backBtn.addEventListener("click", () => setBusMode(returnModeFromDetail));

  // Direct point-to-point planner bindings
  const fromInput = document.getElementById("direct-from-input");
  const toInput = document.getElementById("direct-to-input");
  fromInput.value = "📍 目前位置";

  bindSuggestInput(
    fromInput,
    document.getElementById("direct-from-suggest"),
    (place) => {
      directFrom = place;
      fromInput.value = place.name;
      renderFromStatus();
    }
  );
  bindSuggestInput(
    toInput,
    document.getElementById("direct-to-suggest"),
    (place) => {
      directTo = place;
      toInput.value = place.name;
      runDirectSearch(false);
    }
  );

  document.getElementById("direct-gps-btn").addEventListener("click", async () => {
    directFrom = null;
    fromInput.value = "📍 目前位置";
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
    fromInput.value = oldTo ? oldTo.name : "📍 目前位置";
    directTo = oldFrom;
    toInput.value = oldFrom.name;
    renderFromStatus();

    if (directTo) {
      runDirectSearch(false);
    }
  });

  document.getElementById("direct-search-btn").addEventListener("click", () => {
    runDirectSearch(false);
  });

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
      runDirectSearch(false);
    } else {
      toInput.focus();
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
    if (!q || q === "📍 目前位置") {
      listEl.classList.remove("open");
      return;
    }
    timer = setTimeout(async () => {
      try {
        const data = await apiFetch(`/api/bus/places/suggest?q=${encodeURIComponent(q)}`);
        let places = data.places || [];
        if (!places.length && q.length >= 2) {
          // Typing preview: free Photon only. Google Places is used only when the user
          // taps the explicit "搜尋地址或店家" row below (or presses the search button).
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
                <div style="font-weight:700;">${p.type === "mrt" ? "🚇" : p.type === "place" ? "📍" : "🚌"} ${escapeHtml(p.name)}</div>
                <div class="meta-line" style="margin:0;">${escapeHtml(p.subtitle || "")}</div>
              </div>
              <span style="color:var(--brand);font-size:12px;font-weight:700;">選擇</span>
            </div>
          `
            )
            .join("");

          if (!fromExplicitLookup) {
            const label = items.some((p) => p.type === "place")
              ? `🔎 找不到？精準搜尋「${escapeHtml(q)}」`
              : `📍 搜尋「${escapeHtml(q)}」地址或店家名稱`;
            html += `
              <div class="suggest-item js-geo-lookup" style="background:var(--surface-2);">
                <span style="font-weight:700;color:var(--brand-dark);">${label}</span>
                <span style="color:var(--brand);font-size:12px;font-weight:700;">定位</span>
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
  if (activeRouteKey) {
    loadAndRenderRouteDetail(true, false);
    stopBusAutoRefresh();
    refreshTimer = setInterval(() => {
      if (
        !document.hidden &&
        activeRouteKey &&
        document.getElementById("view-bus")?.classList.contains("active")
      ) {
        loadAndRenderRouteDetail(true, false);
      }
    }, 20000);
  } else if (currentMode === "direct" && currentTimeMode === "now" && directHasResult && directTo) {
    runDirectSearch(true);
    startDirectAutoRefresh();
  }
}

function setBusMode(mode) {
  currentMode = mode;
  stopBusAutoRefresh();
  activeRouteKey = null;

  document.querySelectorAll("#bus-mode-switch .mode-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === mode);
  });

  document.getElementById("bus-mode-switch").style.display = "grid";
  document.getElementById("bus-dir-tabs").style.display = "none";
  document.getElementById("bus-back-btn").style.display = "none";
  document.getElementById("bus-detail-pane").style.display = "none";

  if (mode === "direct") {
    document.getElementById("bus-direct-pane").style.display = "flex";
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
        <span class="js-run-commute" data-idx="${idx}">${c.demo ? "試用：" : "★ "}${escapeHtml(c.from.name)} → ${escapeHtml(c.to.name)}</span>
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
      document.getElementById("direct-from-input").value =
        directFrom ? directFrom.name : "📍 目前位置";
      document.getElementById("direct-to-input").value = directTo.name;
      renderFromStatus();
      runDirectSearch(false);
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

function startDirectAutoRefresh() {
  stopBusAutoRefresh();
  if (currentTimeMode !== "now") return;
  refreshTimer = setInterval(() => {
    if (
      !document.hidden &&
      currentMode === "direct" &&
      currentTimeMode === "now" &&
      !activeRouteKey &&
      directTo &&
      document.getElementById("view-bus").classList.contains("active")
    ) {
      runDirectSearch(true);
    }
  }, 20000);
}

async function resolveTextToPlaceIfNeeded(text) {
  const q = (text || "").trim();
  if (!q || q === "📍 目前位置") return null;
  const data = await apiFetch(`/api/bus/places/suggest?q=${encodeURIComponent(q)}`);
  if (data.places?.[0]) return data.places[0];
  const geo = await apiFetch(
    `/api/geocode/search?q=${encodeURIComponent(q)}&lat=${state.userLat}&lon=${state.userLon}`
  );
  return geo.places?.[0] || null;
}

async function runDirectSearch(silent = false) {
  const seq = ++directSearchSeq;
  const resultsEl = document.getElementById("direct-results");
  const fromInputVal = document.getElementById("direct-from-input").value.trim();
  const toInputVal = document.getElementById("direct-to-input").value.trim();

  if (!silent) {
    if (!directFrom && fromInputVal && fromInputVal !== "📍 目前位置") {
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
    resultsEl.innerHTML = `<div class="empty-state">請先輸入並選擇「終點站牌或捷運站」</div>`;
    return;
  }

  // Planning from "目前位置": make sure the position is real and recent before searching
  if (!directFrom && !silent) {
    resultsEl.innerHTML = `<div class="food-loading" role="status">📍 正在取得目前位置…</div>`;
    await getFreshLocation({ maxAgeMs: 60000, timeoutMs: 6000 });
    if (seq !== directSearchSeq) return;
    renderFromStatus();
  }

  const fromLat = directFrom ? directFrom.lat : state.userLat;
  const fromLon = directFrom ? directFrom.lon : state.userLon;
  if (!silent) {
    resultsEl.innerHTML = '<div class="skeleton"></div><div class="skeleton" style="margin-top:8px;"></div>';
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
    if (currentPriority === "bus_only" && !(data.plans && data.plans.length)) {
      renderDirectResults({
        poles: data.direct_poles || [],
        total_direct_routes: data.total_direct_routes || 0,
      });
    } else {
      renderMultiModalPlans(data);
    }
    if (!silent) startDirectAutoRefresh();
  } catch (err) {
    if (!silent) {
      resultsEl.innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    }
  }
}

/** Format compact ETA text for header multi-bus chips */
function compactEtaText(eta) {
  if (!eta) return "--";
  if (eta.status === "arriving") return "進站中";
  if (eta.seconds !== null && eta.seconds !== undefined) {
    const mins = Math.max(1, Math.round(eta.seconds / 60));
    return `${mins}分`;
  }
  return eta.text || "待發";
}

/** Render inline same-stop multi-bus arrival chips on collapsed plan cards */
function sameStopEtaChipsHtml(plan) {
  const busLegs = (plan.legs || []).filter((l) => l.type === "bus_pole" && (l.routes || []).length > 0);
  if (!busLegs.length) return "";
  return busLegs
    .map((leg, bIdx) => {
      const routes = leg.routes || [];
      const poleName = leg.pole?.name || "站牌";
      const prefix = busLegs.length > 1 ? (bIdx === 0 ? `① ${poleName}：` : `② 轉乘 ${poleName}：`) : `📍 ${poleName}到站：`;
      const chips = routes
        .slice(0, 6)
        .map((r) => {
          const st = r.eta?.status || "";
          const cls = st === "arriving" ? "is-arriving" : st === "soon" ? "is-soon" : "";
          return `<span class="mini-bus-eta ${cls}"><strong>${escapeHtml(r.route_name)}</strong> ${escapeHtml(compactEtaText(r.eta))}</span>`;
        })
        .join("");
      const more = routes.length > 6 ? `<span class="mini-bus-more">+${routes.length - 6}路</span>` : "";
      return `<div class="plan-multi-eta-row"><span class="plan-multi-eta-label">${escapeHtml(prefix)}</span>${chips}${more}</div>`;
    })
    .join("");
}

/** Transfer points of a plan (where one ride ends and the next begins): { name, lat, lon }. */
function transferPoints(plan) {
  const rides = (plan.legs || []).filter((leg) => leg.type === "bus_pole" || leg.type === "mrt");
  return rides.slice(1).map((leg) => {
    const p = leg.type === "mrt" ? leg.from_station || {} : leg.pole || {};
    return { name: leg.type === "mrt" ? metroStationLabel(p) : p.name, lat: p.lat, lon: p.lon };
  }).filter((p) => p.name && p.lat != null && p.lon != null);
}

/** Line badge text: Taipei uses the line id (BL, R…); other cities send a short badge (O, R, C…). */
function lineBadgeHtml(s) {
  const dark = s.line === "Y";
  return `<span class="mrt-code-badge" style="background:${safeHexColor(s.color)};color:${dark ? "#16242b" : "#fff"};">${escapeHtml(s.badge || s.line)}</span>`;
}

/** "🍜 轉乘時順便吃" buttons: open the food page anchored at each transfer point. */
function transferFoodHtml(plan) {
  const points = transferPoints(plan);
  if (!points.length) return "";
  const buttons = points
    .map(
      (p) =>
        `<button class="btn btn-soft btn-sm js-xfer-food" data-name="${escapeHtml(p.name)}" data-lat="${p.lat}" data-lon="${p.lon}" type="button">🍜 ${escapeHtml(p.name)}附近</button>`
    )
    .join("");
  return `<div class="plan-xfer-food"><span>轉乘時順便吃：</span>${buttons}</div>`;
}

/** One-line itinerary strip for a collapsed plan card, e.g. 🚶1分 › 🚌 795／666 › 🚶3分 */
function planStripHtml(plan) {
  const parts = (plan.legs || [])
    .map((leg) => {
      if (leg.type === "walk") {
        return leg.minutes ? `<span class="strip-walk">🚶${leg.minutes}分</span>` : "";
      }
      if (leg.type === "station_access") {
        const accIcon = leg.by === "taxi" ? "🚕" : leg.shuttle ? "🚆" : "🚌🚇";
        return `<span class="strip-bus">${accIcon} ${leg.minutes}分</span>`;
      }
      if (leg.type === "intercity_rail") {
        const icon = leg.mode === "THSR" ? "🚄" : "🚆";
        const train = leg.estimated ? "" : ` ${escapeHtml(leg.dep_time || "")}`;
        return `<span class="strip-mrt-wrap">${icon}<span class="strip-mrt">${escapeHtml(leg.origin_name)}→${escapeHtml(leg.dest_name)}${train}</span></span>`;
      }
      if (leg.type === "bus_pole") {
        const rlist = leg.routes || [];
        const names = rlist.slice(0, 3).map((r) => r.route_name).join("／") || leg.best_route_name || "公車";
        const suffix = rlist.length > 3 ? ` 等${rlist.length}路` : "";
        return `<span class="strip-bus">🚌 ${escapeHtml(names + suffix)}</span>`;
      }
      if (leg.type === "mrt") {
        const segs = leg.segments || [];
        const badges = segs.map(lineBadgeHtml).join("");
        const from = segs[0]?.from_name || leg.from_station?.name || "";
        const to = segs[segs.length - 1]?.to_name || leg.to_station?.name || "";
        const names = from && to ? ` <span class="strip-mrt">${escapeHtml(from)}→${escapeHtml(to)}</span>` : "";
        return `<span class="strip-mrt-wrap">${badges}${names}</span>`;
      }
      return "";
    })
    .filter(Boolean);
  return `<div class="plan-strip">${parts.join('<span class="strip-sep" aria-hidden="true">›</span>')}</div>`;
}

function renderMultiModalPlans(data) {
  const resultsEl = document.getElementById("direct-results");
  const plans = data.plans || [];
  const fromLabel = directFrom ? directFrom.name : "目前位置";

  if (!plans.length) {
    resultsEl.innerHTML = `
      <div class="card empty-state">
        從「${escapeHtml(fromLabel)}」附近找不到可抵達「${escapeHtml(directTo?.name || "終點")}」的大眾運輸路線。<br/>
        可嘗試直接導航前往或確認起終點位置。
      </div>
    `;
    return;
  }

  if (!planExpansionInitialized) {
    expandedPlanIds.add(plans[0].id);
    planExpansionInitialized = true;
  }

  const hasDirectBus = plans.some((p) => p.kind === "bus_direct");
  // Transfer-only results still get the alert: it watches the first bus of the top plan
  const hasAnyBus = plans.some((p) => (p.legs || []).some((l) => l.type === "bus_pole"));
  const defaultOriginWarning =
    !directFrom && locationIsDefault()
      ? `<div class="loc-status is-warn">${escapeHtml(locationStatusText())}。起點不是你的實際位置。 ${pickLocationButtonHtml()}</div>`
      : "";
  const tMode = data.time_mode || "now";
  const timeModeBanner =
    tMode !== "now" && data.target_label
      ? `<div class="mrt-exit-hint" style="margin-bottom:8px;">📅 ${tMode === "arrive" ? `設定 <strong>${escapeHtml(data.target_label)} 前抵達</strong>（已反推建議出發時間）` : `設定 <strong>${escapeHtml(data.target_label)} 出發</strong>`}・公車與捷運依一般班距估算</div>`
      : "";
  const cityNotes = (data.city?.notices || []).filter(Boolean);
  const cityBanner = cityNotes.length
    ? `<div class="mrt-exit-hint" style="margin-bottom:8px;">🏙️ ${cityNotes.map((n) => escapeHtml(n)).join("<br/>")}</div>`
    : "";
  const summaryBanner = `${defaultOriginWarning}${timeModeBanner}${cityBanner}
    <div class="plan-results-bar">
      <span><strong>${plans.length}</strong> 套多元方案・${escapeHtml(data.now_time || "")} 更新</span>
      <div class="plan-results-actions">
        ${directTo && !data.city && (hasDirectBus || hasAnyBus) ? `<button id="btn-board-alert-plan" class="btn btn-primary btn-sm" type="button">🔔 有車提醒上車</button>` : ""}
        ${directTo ? `<button id="btn-dest-food-plan" class="btn btn-soft btn-sm" type="button">🍜 目的地美食</button>` : ""}
        ${directTo ? `<a class="btn btn-dark btn-sm" href="${buildWalkNavUrl(directTo.lat, directTo.lon, directTo.name)}" target="_blank" rel="noopener">🧭 導航終點</a>` : ""}
        <button id="btn-refresh-direct" class="btn btn-soft btn-sm" type="button">↻ 更新</button>
      </div>
    </div>
  `;

  const polesToLock = [];
  const routesForAlight = [];
  const cardsHtml = plans
    .map((plan, idx) => {
      const badgesHtml = (plan.badges || [])
        .map((b) => `<span class="dir-badge">${escapeHtml(b)}</span>`)
        .join("");

      const legsHtml = (plan.legs || [])
        .map((leg, legIdx) => {
          if (leg.type === "walk") {
            return `
              <div class="plan-leg-walk">
                <span>🚶 ${escapeHtml(leg.text)}</span>
                <strong>${leg.distance_m}m・約 ${leg.minutes} 分</strong>
              </div>
            `;
          }
          if (leg.type === "station_access") {
            const hint =
              leg.direction === "from_station" && leg.by !== "taxi" && plan.legs?.some((l) => l.type === "intercity_rail" && l.mode === "THSR")
                ? THSR_TRANSFER_HINTS[leg.station_id]
                : null;
            const accIcon = leg.by === "taxi" ? "🚕" : leg.shuttle ? "🚆" : "🚌🚇";
            return `
              <div class="plan-leg-walk">
                <span>${accIcon} ${escapeHtml(leg.text)}</span>
                <strong>約 ${leg.minutes} 分</strong>
              </div>
              ${hint ? `<div class="mrt-exit-hint">🚉 <strong>${escapeHtml(leg.station_name)}站進市區：</strong>${escapeHtml(hint.text)}</div>` : ""}
            `;
          }
          if (leg.type === "intercity_rail") {
            const isThsr = leg.mode === "THSR";
            const icon = isThsr ? "🚄" : "🚆";
            const x = leg.transfer;
            const title = leg.estimated
              ? `${icon} ${escapeHtml(leg.origin_name)}站 → ${escapeHtml(leg.dest_name)}站（車程約 ${leg.est_ride_min} 分・估算）`
              : `${icon} ${escapeHtml(leg.train_type || "")} ${escapeHtml(leg.train_no || "")} 次${leg.next_day ? "（明天）" : ""}`;
            const timeLine = leg.estimated
              ? `<div class="meta-line" style="margin-top:4px;">⚠️ 暫時取不到時刻表，時間為估算；請按右邊按鈕查實際班次</div>`
              : `<div style="margin-top:4px;"><strong style="font-size:14.5px;">${escapeHtml(leg.dep_time)} ${escapeHtml(leg.origin_name)}站 → ${escapeHtml(leg.arr_time)} ${escapeHtml(leg.dest_name)}站</strong>・車程 ${leg.ride_min} 分</div>
                 ${x ? `<div class="meta-line" style="margin-top:2px;">🔁 ${escapeHtml(x.leg1.arr_time)} 在<strong>${escapeHtml(x.station.name)}站</strong>下車，等 ${x.wait_min} 分轉 ${escapeHtml(x.leg2.train_type)} ${escapeHtml(x.leg2.train_no)} 次（${escapeHtml(x.leg2.dep_time)} 開）</div>` : ""}`;
            return `
              <div class="plan-leg-mrt">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
                  <strong>${title}</strong>
                  <button class="btn btn-primary btn-sm js-open-intercity-rail" data-mode="${escapeHtml(leg.mode)}" data-orig="${escapeHtml(leg.origin_id)}" data-dest="${escapeHtml(leg.dest_id)}" data-date="${escapeHtml(leg.target_date || data.target_date || "")}" type="button">${isThsr ? "🚄 查高鐵班次與票價" : "🚆 查台鐵班次與票價"}</button>
                </div>
                ${timeLine}
              </div>
            `;
          }
          if (leg.type === "mrt") {
            const fromSt = leg.from_station || {};
            const toSt = leg.to_station || {};
            const segsHtml = (leg.segments || [])
              .map(
                (s) => `
              <div class="mrt-seg-row">
                ${lineBadgeHtml(s)}
                <span><strong>${escapeHtml(s.from_name)}</strong> → <strong>${escapeHtml(s.to_name)}</strong></span>
                <span class="meta-line" style="margin:0;">（${s.stops}站・約${s.est_min}分・往${escapeHtml(s.headsign)}）</span>
              </div>
            `
              )
              .join("");
            const exitHintHtml = leg.exit_hint
              ? `<div class="mrt-exit-hint">🚪 <strong>${escapeHtml(toSt.name || "")}出站指引：</strong>${escapeHtml(leg.exit_hint)}</div>`
              : "";
            return `
              <div class="plan-leg-mrt">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
                  <strong>${metroLegTitle(leg)}（${escapeHtml(leg.wait_text || "")}・車程約 ${leg.ride_min} 分）</strong>
                  <div style="display:flex;gap:6px;">
                    <a class="btn btn-outline btn-sm" href="${buildWalkNavUrl(fromSt.lat, fromSt.lon, metroStationLabel(fromSt))}" target="_blank" rel="noopener">🧭 導航去進站</a>
                    <button class="btn btn-soft btn-sm js-plan-open-mrt" data-sys="${escapeHtml(fromSt.system || "TRTC")}" data-uid="${escapeHtml(fromSt.uid || "")}" type="button">🚇 看進站倒數</button>
                  </div>
                </div>
                ${segsHtml}
                ${exitHintHtml}
              </div>
            `;
          }
          if (leg.type === "bus_pole") {
            const pole = leg.pole || {};
            const pIdx = polesToLock.length;
            const routes = leg.routes || [];
            polesToLock.push({ pole, routes });
            const listKey = `${plan.id}|${pole.pole_id || pIdx}`;
            // Minutes until the rider reaches this pole: a bus due before that will be gone
            const prevLeg = plan.legs[legIdx - 1];
            const reachSec = legIdx === 1 && prevLeg?.type === "walk" ? (prevLeg.minutes || 0) * 60 : 0;
            const extraCount = Math.max(0, routes.length - ROUTES_PREVIEW_COUNT);
            const isMissed = (r) => reachSec > 60 && r.eta?.seconds != null && r.eta.seconds >= 0 && r.eta.seconds < reachSec - 20;
            // The planner treats a far-off live countdown as an outlier and uses the headway;
            // say so on the recommended row instead of showing two contradicting numbers.
            const outlierNote = (r) => {
              if (legIdx !== 1 || r.route_name !== leg.best_route_name || r.eta?.seconds == null || leg.wait_min == null) return "";
              const liveMin = Math.round(r.eta.seconds / 60);
              const planMin = Math.round(reachSec / 60) + leg.wait_min;
              if (liveMin - planMin < 10) return "";
              return `<div class="meta-line eta-outlier-note">即時 ${liveMin} 分（疑似異常，依班距估約 ${planMin} 分）</div>`;
            };
            const routesHtml = routes
              .map((r, rIdx) => {
                const aIdx = routesForAlight.length;
                routesForAlight.push(r);
                return `
              <div class="route-row ${r.nationwide ? "" : "js-direct-open-route"} ${rIdx >= ROUTES_PREVIEW_COUNT ? "route-extra" : ""} ${isMissed(r) ? "is-missed" : ""}" data-route="${escapeHtml(r.route_key)}" data-gb="${escapeHtml(r.go_back || r.dest_go_back)}">
                <div style="display:flex;align-items:flex-start;gap:10px;min-width:0;flex:1;">
                  ${etaPillHtml(r.eta)}
                  <div style="min-width:0;flex:1;">
                    <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                      <span class="route-num" style="min-width:auto;">${escapeHtml(r.route_name)}</span>
                      <span style="font-weight:700;font-size:13.5px;">往 ${escapeHtml(r.headsign)}</span>
                      ${r.via_turnaround ? `<span class="dir-badge">原車折返免換車</span>` : ""}
                      ${rIdx === 0 && r.route_name === leg.best_route_name ? `<span class="plan-best-route-tag">建議先搭</span>` : ""}
                      ${isMissed(r) ? `<span class="dir-badge is-missed">走到站前會開走</span>` : ""}
                    </div>
                    <div class="meta-line" style="margin-top:2px;">
                      搭 <strong>${r.stops_count}</strong> 站（約 ${r.est_ride_min} 分）→ 下車：<strong>${escapeHtml(r.dest_stop_name)}</strong>
                    </div>
                    ${outlierNote(r)}
                    ${viaStopsHtml(r)}
                    ${r.approaching_bus ? `<div>${crowdBadgeHtml(r.approaching_bus)}</div>` : ""}
                  </div>
                </div>
                ${
                  r.nationwide
                    ? ""
                    : `<div style="display:flex;flex-direction:column;align-items:flex-end;gap:5px;flex-shrink:0;">
                  <button class="btn btn-outline btn-sm js-route-alight" data-aidx="${aIdx}" type="button">🎯 下車提醒</button>
                  <span style="color:var(--brand);font-weight:700;font-size:12px;">站序 ›</span>
                </div>`
                }
              </div>
            `;
              })
              .join("");

            return `
              <div class="plan-leg-bus">
                <div class="stop-card-head">
                  <div>
                    <div class="stop-title" style="font-size:15px;">
                      <span>🚌 ${escapeHtml(pole.name)}</span>
                      <span class="dir-badge">${escapeHtml(pole.compass?.arrow || "")} ${escapeHtml(pole.compass?.label || "")}</span>
                    </div>
                    <div class="meta-line">${escapeHtml(pole.address || "")}</div>
                    <div style="font-size:12px;font-weight:700;color:var(--ok);margin-top:2px;">✅ ${escapeHtml(pole.summary || "")}</div>
                  </div>
                </div>
                <div style="display:flex;gap:6px;margin:8px 0;flex-wrap:wrap;">
                  <a class="btn btn-primary btn-sm" href="${buildWalkNavUrl(pole.lat, pole.lon, pole.name)}" target="_blank" rel="noopener">🧭 導航去站牌</a>
                  <button class="btn btn-dark btn-sm js-plan-lock-pole" data-pidx="${pIdx}" type="button">🗺️ 地圖標示站牌</button>
                  ${routes[0]?.dest_lat != null && routes[0]?.dest_lon != null ? `<button class="btn btn-outline btn-sm js-plan-board-pole" data-pidx="${pIdx}" type="button">🔔 到站提醒</button>` : ""}
                </div>
                <div class="same-pole-banner">📋 同站牌可搭路線到站時間一覽（共 ${routes.length} 路）</div>
                <div class="plan-route-list ${expandedRouteLists.has(listKey) ? "show-all" : ""}" data-list-key="${escapeHtml(listKey)}">
                  ${routesHtml}
                  ${
                    extraCount
                      ? `<button class="plan-more-routes js-plan-more-routes" type="button" data-more="展開同站其餘 ${extraCount} 路公車到站時間 ▾" data-less="收合路線列表 ▴">${expandedRouteLists.has(listKey) ? "收合路線列表 ▴" : `展開同站其餘 ${extraCount} 路公車到站時間 ▾`}</button>`
                      : ""
                  }
                </div>
              </div>
            `;
          }
          return "";
        })
        .join("");

      const isOpen = expandedPlanIds.has(plan.id);
      const transferText = plan.transfers ? `轉乘 ${plan.transfers} 次` : "免轉乘";
      return `
        <div class="plan-card ${idx === 0 ? "is-best" : ""} ${isOpen ? "is-open" : ""}" data-plan-id="${escapeHtml(plan.id)}">
          <div class="plan-card-head js-plan-toggle" role="button" tabindex="0" aria-expanded="${isOpen}">
            <div class="plan-head-main">
              <div class="plan-head-title">
                <strong>方案 ${idx + 1}</strong>
                ${badgesHtml}
              </div>
              ${planStripHtml(plan)}
              ${sameStopEtaChipsHtml(plan)}
              <div class="meta-line">走 ${plan.total_walk_m}m・${transferText}</div>
            </div>
            <div class="plan-eta-box">
              <div class="plan-total-min">約 ${plan.total_min} 分</div>
              ${
                tMode === "arrive"
                  ? `<div class="plan-arrive-at" style="${plan.is_past_departure ? "color:var(--danger-text);font-weight:700;" : "font-weight:700;"}">${plan.is_past_departure ? "⚠️ 建議已過" : `建議 ${escapeHtml(plan.departure_time || "")} 出發`}</div><div class="meta-line" style="margin:0;font-size:11px;">${escapeHtml(plan.arrival_time || "")} 抵達</div>`
                  : tMode === "depart"
                  ? `<div class="plan-arrive-at">${escapeHtml(plan.departure_time || "")} → ${escapeHtml(plan.arrival_time || "")}${plan.crosses_midnight ? "(隔日)" : ""}</div>`
                  : plan.next_day
                  ? `<div class="plan-arrive-at" style="font-weight:700;">明天 ${escapeHtml(plan.departure_time || "")} 出發</div><div class="meta-line" style="margin:0;font-size:11px;">${escapeHtml(plan.arrival_time || "")} 抵達</div>`
                  : `<div class="plan-arrive-at">${escapeHtml(plan.arrival_time || "")}${plan.crosses_midnight ? "(隔日)" : ""} 抵達</div>`
              }
              <div class="plan-chevron" aria-hidden="true">▾</div>
            </div>
          </div>
          <div class="plan-legs">
            <div class="plan-summary-line">${escapeHtml(plan.kind_label)}｜${escapeHtml(plan.summary_text)}</div>
            ${legsHtml}
            ${transferFoodHtml(plan)}
          </div>
        </div>
      `;
    })
    .join("");

  resultsEl.innerHTML = summaryBanner + cardsHtml;

  resultsEl.querySelector("#btn-refresh-direct")?.addEventListener("click", () => {
    runDirectSearch(false);
    showToast("已更新最新公車＋捷運抵達時間");
  });

  resultsEl.querySelector("#btn-dest-food-plan")?.addEventListener("click", () => {
    if (onOpenFoodCb && directTo) {
      onOpenFoodCb({ label: `📍 ${directTo.name}`, lat: directTo.lat, lon: directTo.lon });
    }
  });

  resultsEl.querySelector("#btn-board-alert-plan")?.addEventListener("click", () => {
    if (!directTo) return;
    if (!hasDirectBus) {
      const item = polesToLock[0];
      const r0 = item?.routes?.[0];
      if (item?.pole && r0?.dest_lat != null && r0?.dest_lon != null) {
        openBoardingModal({
          fromLat: item.pole.lat,
          fromLon: item.pole.lon,
          fromName: item.pole.name,
          toLat: r0.dest_lat,
          toLon: r0.dest_lon,
          toName: r0.dest_stop_name || "下車站",
          poleId: item.pole.pole_id || null,
        });
        return;
      }
    }
    openBoardingModal({
      fromLat: directFrom ? directFrom.lat : state.userLat,
      fromLon: directFrom ? directFrom.lon : state.userLon,
      fromName: fromLabel,
      toLat: directTo.lat,
      toLon: directTo.lon,
      toName: directTo.name,
    });
  });

  resultsEl.querySelectorAll(".js-plan-board-pole").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const item = polesToLock[Number(btn.dataset.pidx)];
      const r0 = item?.routes?.[0];
      if (!item?.pole || r0?.dest_lat == null || r0?.dest_lon == null) return;
      openBoardingModal({
        fromLat: item.pole.lat,
        fromLon: item.pole.lon,
        fromName: item.pole.name,
        toLat: r0.dest_lat,
        toLon: r0.dest_lon,
        toName: r0.dest_stop_name || "下車站",
        poleId: item.pole.pole_id || null,
      });
    });
  });

  resultsEl.querySelectorAll(".js-route-alight").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const r = routesForAlight[Number(btn.dataset.aidx)];
      if (!r) return;
      openAlightModal({
        routeKey: r.route_key,
        routeName: r.route_name,
        destGoBack: r.dest_go_back || r.go_back,
        destStopName: r.dest_stop_name,
        destPos: r.dest_pos ?? null,
        destLat: r.dest_lat ?? null,
        destLon: r.dest_lon ?? null,
        prefillBusId: r.approaching_bus?.bus_id || "",
      });
    });
  });

  resultsEl.querySelectorAll(".js-plan-toggle").forEach((head) => {
    const toggle = () => {
      const card = head.closest(".plan-card");
      const planId = card.dataset.planId;
      const open = !card.classList.contains("is-open");
      card.classList.toggle("is-open", open);
      head.setAttribute("aria-expanded", String(open));
      if (open) expandedPlanIds.add(planId);
      else expandedPlanIds.delete(planId);
    };
    head.addEventListener("click", toggle);
    head.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        toggle();
      }
    });
  });

  resultsEl.querySelectorAll(".js-plan-more-routes").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const list = btn.closest(".plan-route-list");
      const showAll = !list.classList.contains("show-all");
      list.classList.toggle("show-all", showAll);
      btn.textContent = showAll ? btn.dataset.less : btn.dataset.more;
      if (showAll) expandedRouteLists.add(list.dataset.listKey);
      else expandedRouteLists.delete(list.dataset.listKey);
    });
  });

  resultsEl.querySelectorAll(".js-direct-open-route").forEach((row) => {
    row.addEventListener("click", () => {
      openBusRoute(row.dataset.route, row.dataset.gb, "direct");
    });
  });

  resultsEl.querySelectorAll(".js-open-intercity-rail").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      window.dispatchEvent(
        new CustomEvent("twtf:open-rail", {
          detail: {
            mode: btn.dataset.mode,
            origin: btn.dataset.orig,
            dest: btn.dataset.dest,
            date: btn.dataset.date || "",
          },
        })
      );
    });
  });

  resultsEl.querySelectorAll(".js-plan-open-mrt").forEach((btn) => {
    btn.addEventListener("click", () => {
      window.dispatchEvent(
        new CustomEvent("twtf:open-mrt", { detail: { system: btn.dataset.sys || "TRTC", uid: btn.dataset.uid } })
      );
    });
  });

  resultsEl.querySelectorAll(".js-xfer-food").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (!onOpenFoodCb) return;
      onOpenFoodCb({ label: `🔁 ${btn.dataset.name}`, lat: Number(btn.dataset.lat), lon: Number(btn.dataset.lon) });
    });
  });

  resultsEl.querySelectorAll(".js-plan-lock-pole").forEach((btn) => {
    btn.addEventListener("click", () => {
      const entry = polesToLock[Number(btn.dataset.pidx)];
      if (!entry || !onLockMapCb) return;
      const topRoute = entry.routes?.[0];
      onLockMapCb({
        routeKey: topRoute?.route_key || "",
        routeName: `${entry.pole.name}（${entry.routes.length}路）`,
        goBack: topRoute?.go_back || "0",
        headsign: `往 ${directTo?.name || "目的地"}`,
        targetStop: entry.pole,
        oppositeStop: null,
      });
    });
  });
}

function renderDirectResults(data) {
  const resultsEl = document.getElementById("direct-results");
  const poles = data.poles || [];
  const fromLabel = directFrom ? directFrom.name : "目前位置";

  if (!poles.length) {
    resultsEl.innerHTML = `
      <div class="card empty-state">
        從「${escapeHtml(fromLabel)}」550m 內找不到一班直達「${escapeHtml(directTo?.name || "終點")}」的雙北公車。<br/>
        建議改搭捷運或至站牌地圖查看周邊轉乘路線。
      </div>
    `;
    return;
  }

  const summaryBanner = `
    <div class="status-banner verified" style="margin-bottom:10px;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
      <span>共找到 <strong>${poles.length}</strong> 根可上車站牌・<strong>${data.total_direct_routes}</strong> 條直達公車（每 20 秒更新）</span>
      <div style="display:flex;gap:6px;flex-wrap:wrap;">
        ${directTo ? `<button id="btn-board-alert-direct" class="btn btn-primary btn-sm" type="button">🔔 有車提醒上車</button>` : ""}
        ${directTo ? `<a class="btn btn-dark btn-sm" href="${buildWalkNavUrl(directTo.lat, directTo.lon, directTo.name)}" target="_blank" rel="noopener">🧭 直接導航終點</a>` : ""}
        <button id="btn-refresh-direct" class="btn btn-soft btn-sm" type="button">↻ 更新</button>
      </div>
    </div>
  `;

  const directRoutesForAlight = [];
  const cardsHtml = poles
    .map((pole, pIdx) => {
      const routesHtml = routesWithClosedFold(pole.routes, (r) => {
          const aIdx = directRoutesForAlight.length;
          directRoutesForAlight.push(r);
          return `
        <div class="route-row js-direct-open-route" data-route="${escapeHtml(r.route_key)}" data-gb="${escapeHtml(r.dest_go_back || r.go_back)}">
          <div style="display:flex;align-items:flex-start;gap:10px;min-width:0;flex:1;">
            ${etaPillHtml(r.eta)}
            <div style="min-width:0;flex:1;">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                <span class="route-num" style="min-width:auto;">${escapeHtml(r.route_name)}</span>
                <span style="font-weight:700;font-size:13.5px;">往 ${escapeHtml(r.headsign)}</span>
                ${r.via_turnaround ? `<span class="dir-badge">原車折返免換車</span>` : ""}
              </div>
              <div class="meta-line" style="margin-top:2px;">
                搭 <strong>${r.stops_count}</strong> 站（約 ${r.est_ride_min} 分）→ 下車：<strong>${escapeHtml(r.dest_stop_name)}</strong>（距終點 ${r.dest_distance_m}m）
              </div>
              ${r.approaching_bus ? `<div>${crowdBadgeHtml(r.approaching_bus)}</div>` : ""}
            </div>
          </div>
          <div style="display:flex;flex-direction:column;align-items:flex-end;gap:5px;flex-shrink:0;">
            <button class="btn btn-outline btn-sm js-direct-route-alight" data-aidx="${aIdx}" type="button">🎯 下車提醒</button>
            <span style="color:var(--brand);font-weight:700;font-size:12px;">站序 ›</span>
          </div>
        </div>
      `;
        });

      return `
        <div class="pole-direct-card">
          <div class="pole-direct-head">
            <div class="stop-card-head">
              <div>
                <div class="stop-title">
                  <span>📍 ${escapeHtml(pole.name)}</span>
                  <span class="dir-badge">${escapeHtml(pole.compass?.arrow || "")} ${escapeHtml(pole.compass?.label || "")}</span>
                </div>
                <div class="meta-line">
                  步行 ${pole.distance_m}m（約 ${pole.walk_min} 分）${pole.address ? `｜${escapeHtml(pole.address)}` : ""}
                </div>
                <div style="font-size:12.5px;font-weight:700;color:var(--ok);margin-top:4px;">
                  ✅ ${escapeHtml(pole.summary)}
                </div>
              </div>
            </div>
            <div style="display:flex;gap:6px;margin-top:8px;flex-wrap:wrap;">
              <a class="btn btn-primary btn-sm" href="${buildWalkNavUrl(pole.lat, pole.lon, pole.name)}" target="_blank" rel="noopener">🧭 導航去這根站牌</a>
              <button class="btn btn-dark btn-sm js-direct-lock-pole" data-pidx="${pIdx}" type="button">🗺️ 在地圖標示站牌</button>
            </div>
          </div>
          <div class="pole-direct-body">
            ${routesHtml}
          </div>
        </div>
      `;
    })
    .join("");

  resultsEl.innerHTML = summaryBanner + cardsHtml;

  resultsEl.querySelector("#btn-refresh-direct")?.addEventListener("click", () => {
    runDirectSearch(false);
    showToast("已更新同站牌各路線進站時間");
  });

  resultsEl.querySelector("#btn-board-alert-direct")?.addEventListener("click", () => {
    if (!directTo) return;
    openBoardingModal({
      fromLat: directFrom ? directFrom.lat : state.userLat,
      fromLon: directFrom ? directFrom.lon : state.userLon,
      fromName: fromLabel,
      toLat: directTo.lat,
      toLon: directTo.lon,
      toName: directTo.name,
    });
  });

  resultsEl.querySelectorAll(".js-direct-route-alight").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const r = directRoutesForAlight[Number(btn.dataset.aidx)];
      if (!r) return;
      openAlightModal({
        routeKey: r.route_key,
        routeName: r.route_name,
        destGoBack: r.dest_go_back || r.go_back,
        destStopName: r.dest_stop_name,
        destPos: r.dest_pos ?? null,
        destLat: r.dest_lat ?? null,
        destLon: r.dest_lon ?? null,
        prefillBusId: r.approaching_bus?.bus_id || "",
      });
    });
  });

  resultsEl.querySelectorAll(".js-direct-open-route").forEach((row) => {
    row.addEventListener("click", () => {
      openBusRoute(row.dataset.route, row.dataset.gb, "direct");
    });
  });

  resultsEl.querySelectorAll(".js-direct-lock-pole").forEach((btn) => {
    btn.addEventListener("click", () => {
      const pole = poles[Number(btn.dataset.pidx)];
      if (!pole || !onLockMapCb) return;
      const topRoute = pole.routes?.[0];
      onLockMapCb({
        routeKey: topRoute?.route_key || "",
        routeName: `${pole.name}（${pole.direct_count}路直達）`,
        goBack: topRoute?.go_back || "0",
        headsign: `往 ${directTo?.name || "目的地"}`,
        targetStop: pole,
        oppositeStop: null,
      });
    });
  });
}

export function renderFavoriteChips() {
  const favs = getFavoriteRoutes();
  const merged = [...favs];
  for (const d of DEFAULT_CHIPS) {
    if (!merged.some((m) => m.name === d.name)) merged.push(d);
  }
  const chipsMarkup = merged
    .map(
      (r) =>
        `<button class="chip js-chip-route" data-q="${escapeHtml(r.name)}" data-key="${escapeHtml(r.route_key || "")}" type="button">🚌 ${escapeHtml(r.name)}</button>`
    )
    .join("");

  const row = document.getElementById("bus-fav-chips");
  if (row) {
    row.innerHTML = chipsMarkup;
    row.querySelectorAll(".js-chip-route").forEach((ch) => {
      ch.addEventListener("click", () => {
        if (ch.dataset.key) {
          openBusRoute(ch.dataset.key, "auto", "route");
        } else {
          document.getElementById("bus-route-input").value = ch.dataset.q;
          searchBusRoutes(ch.dataset.q);
        }
      });
    });
  }

  const pinned = document.getElementById("bus-pinned-routes");
  if (pinned) {
    pinned.innerHTML = `<span style="font-size:12px;color:var(--text-muted);font-weight:700;align-self:center;flex-shrink:0;">常用：</span>${chipsMarkup}`;
    pinned.querySelectorAll(".js-chip-route").forEach((ch) => {
      ch.addEventListener("click", () => {
        if (ch.dataset.key) {
          openBusRoute(ch.dataset.key, "auto", "direct");
        } else {
          setBusMode("route");
          document.getElementById("bus-route-input").value = ch.dataset.q;
          searchBusRoutes(ch.dataset.q);
        }
      });
    });
  }
}

export async function searchBusRoutes(q) {
  const seq = ++routeSearchSeq;
  const box = document.getElementById("bus-search-results");
  if (!q) {
    box.innerHTML = `<div class="empty-state">請輸入公車路線號碼或關鍵字</div>`;
    return;
  }
  box.innerHTML = '<div class="skeleton"></div>';
  try {
    const data = await apiFetch(`/api/bus/route/search?q=${encodeURIComponent(q)}`);
    if (seq !== routeSearchSeq) return;
    const routes = data.routes || [];
    const stops = data.stops || [];

    if (!routes.length && !stops.length) {
      box.innerHTML = `<div class="empty-state">找不到「${escapeHtml(q)}」相關公車路線或站牌</div>`;
      return;
    }

    let html = "";
    if (routes.length) {
      html += `<div class="card">
        <div style="font-weight:700;margin-bottom:4px;">符合的雙北公車路線（${routes.length}）</div>
        ${routes
          .map(
            (r) => `
          <div class="route-row js-pick-route" data-key="${escapeHtml(r.route_key)}">
            <div>
              <div style="display:flex;align-items:center;gap:8px;">
                <span class="route-num">${escapeHtml(r.name)}</span>
                <span class="dir-badge">${r.city === "TPE" ? "台北市" : "新北市"}</span>
              </div>
              <div class="meta-line">${escapeHtml(r.departure)} ⇄ ${escapeHtml(r.destination)} ${r.provider ? `｜${escapeHtml(r.provider)}` : ""}</div>
            </div>
            <span style="color:var(--brand);font-weight:700;">查看 ›</span>
          </div>
        `
          )
          .join("")}
      </div>`;
    }

    if (stops.length) {
      html += `<div class="card" style="margin-top:10px;">
        <div style="font-weight:700;margin-bottom:4px;">同名站牌（已分方向列出）</div>
        ${stops
          .map(
            (s) => `
          <div class="route-row js-pick-stop" data-lat="${s.lat}" data-lon="${s.lon}">
            <div>
              <div style="font-weight:700;">${escapeHtml(s.name)} <span class="dir-badge">${escapeHtml(s.compass?.arrow || "")} ${escapeHtml(s.compass?.label || "")}</span></div>
              <div class="meta-line">${escapeHtml(s.address || "")}</div>
              <div class="meta-line">路線：${escapeHtml((s.route_names || []).join("、"))}</div>
            </div>
            <span style="color:var(--brand);font-weight:700;">地圖 ›</span>
          </div>
        `
          )
          .join("")}
      </div>`;
    }

    box.innerHTML = html;
    box.querySelectorAll(".js-pick-route").forEach((el) => {
      el.addEventListener("click", () => openBusRoute(el.dataset.key, "auto", "route"));
    });
    box.querySelectorAll(".js-pick-stop").forEach((el) => {
      el.addEventListener("click", () => {
        window.dispatchEvent(
          new CustomEvent("twtf:focus-map", {
            detail: { lat: Number(el.dataset.lat), lon: Number(el.dataset.lon) },
          })
        );
      });
    });
  } catch (err) {
    box.innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
  }
}

export async function openBusRoute(routeKey, preferredGoBack = "auto", returnTo = currentMode) {
  returnModeFromDetail = returnTo || "route";
  activeRouteKey = routeKey;
  activeGoBack = preferredGoBack || "auto";
  lastRouteDetailData = null;

  document.getElementById("bus-mode-switch").style.display = "none";
  document.getElementById("bus-direct-pane").style.display = "none";
  document.getElementById("bus-search-pane").style.display = "none";
  document.getElementById("bus-detail-pane").style.display = "flex";
  document.getElementById("bus-back-btn").style.display = "inline-flex";
  document.getElementById("bus-detail-pane").innerHTML = '<div class="skeleton"></div>';

  // "Nearest correct stop" is only meaningful with a real, recent position
  await getFreshLocation({ maxAgeMs: 60000, timeoutMs: 4000 });
  await loadAndRenderRouteDetail(false, true);

  stopBusAutoRefresh();
  refreshTimer = setInterval(() => {
    if (
      !document.hidden &&
      activeRouteKey &&
      document.getElementById("view-bus").classList.contains("active")
    ) {
      loadAndRenderRouteDetail(true, false);
    }
  }, 20000);
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden || !document.getElementById("view-bus")?.classList.contains("active")) {
    return;
  }
  if (activeRouteKey) {
    loadAndRenderRouteDetail(true, false);
  } else if (currentMode === "direct" && currentTimeMode === "now" && directTo && directHasResult) {
    runDirectSearch(true);
  }
});

function scrollToNearestStop(pane) {
  const nearestEl = pane?.querySelector(".timeline-item.is-nearest");
  if (!nearestEl) return;
  requestAnimationFrame(() => {
    setTimeout(() => {
      nearestEl.scrollIntoView({ behavior: "smooth", block: "center" });
    }, 60);
  });
}

async function loadAndRenderRouteDetail(silent = false, scrollNearest = false, useCachedForTab = false) {
  if (!activeRouteKey) return;
  const seq = ++routeDetailSeq;
  const targetKey = activeRouteKey;
  try {
    let data;
    if (useCachedForTab && lastRouteDetailData && lastRouteDetailData.route?.route_key === targetKey) {
      data = lastRouteDetailData;
    } else {
      data = await apiFetch(
        `/api/bus/route/${encodeURIComponent(targetKey)}?lat=${state.userLat}&lon=${state.userLon}`
      );
      if (seq !== routeDetailSeq || activeRouteKey !== targetKey) return;
      lastRouteDetailData = data;
    }
    const route = data.route;
    const dirs = data.directions || {};
    const dirKeys = Object.keys(dirs);
    if (activeGoBack === "auto" && dirKeys.length) {
      let bestKey = dirKeys[0];
      let bestDist = dirs[bestKey]?.recommended_stop?.distance_m ?? 999999;
      for (const k of dirKeys.slice(1)) {
        const d = dirs[k]?.recommended_stop?.distance_m ?? 999999;
        if (d + 180 < bestDist) {
          bestDist = d;
          bestKey = k;
        }
      }
      activeGoBack = bestKey;
    } else if (!dirs[activeGoBack]) {
      activeGoBack = dirKeys[0] || "0";
    }

    document.getElementById("bus-header-title").textContent = `${route.name} 路公車`;
    document.getElementById("bus-header-sub").textContent = `${route.provider || ""}｜${route.ticket_desc || ""}｜首末班 ${route.first_bus || "--"}–${route.last_bus || "--"}`;

    const tabsEl = document.getElementById("bus-dir-tabs");
    tabsEl.style.display = dirKeys.length ? "grid" : "none";
    tabsEl.innerHTML = dirKeys
      .map((k) => {
        const d = dirs[k];
        return `<button class="dir-tab ${k === activeGoBack ? "active" : ""}" data-gb="${escapeHtml(k)}" type="button">${escapeHtml(d.label)}</button>`;
      })
      .join("");

    tabsEl.querySelectorAll(".dir-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeGoBack = btn.dataset.gb;
        loadAndRenderRouteDetail(true, true, true);
      });
    });

    const curDir = dirs[activeGoBack];
    renderDirectionDetail(route, curDir, scrollNearest);
  } catch (err) {
    if (!silent) {
      document.getElementById("bus-detail-pane").innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    }
  }
}

function renderDirectionDetail(route, curDir, scrollNearest = false) {
  const pane = document.getElementById("bus-detail-pane");
  if (!curDir) {
    pane.innerHTML = `<div class="empty-state">此方向尚無站序資料</div>`;
    return;
  }

  const rec = curDir.recommended_stop;
  const opp = curDir.opposite_stop;
  const isFav = getFavoriteRoutes().some((r) => r.route_key === route.route_key);

  let guideHtml = "";
  if (rec) {
    const catchColor =
      rec.catch_status === "ok"
        ? "var(--ok)"
        : rec.catch_status === "hurry"
        ? "var(--warn)"
        : rec.catch_status === "missed"
        ? "var(--danger)"
        : "var(--text-muted)";

    guideHtml = `
      <div class="card card-guide">
        <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;">
          <div>
            <div style="font-size:12px;font-weight:700;color:var(--brand-dark);">✅ 防走錯方向・最近正確站牌</div>
            <div class="stop-title" style="margin-top:2px;">
              <span>${escapeHtml(rec.name)}</span>
              <span class="dir-badge">${escapeHtml(rec.compass?.arrow || "")} ${escapeHtml(rec.compass?.label || "")}</span>
            </div>
          </div>
          ${etaPillHtml(rec.eta)}
        </div>
        <div class="meta-line">📍 站牌位置：${escapeHtml(rec.address || "請見地圖綠點位置")}${rec.distance_m != null ? `・${escapeHtml(distanceFromLabel())} ${formatDistance(rec.distance_m)}` : ""}</div>
        ${locationIsDefault() ? `<div class="loc-status is-warn">${escapeHtml(locationStatusText())}・「最近站牌」是依預設位置算的 ${pickLocationButtonHtml()}</div>` : ""}
        ${
          rec.distance_m != null && rec.distance_m > FAR_STOP_M
            ? `<div class="loc-status is-warn far-stop-hint">最近的站牌也要 ${formatDistance(rec.distance_m)}，走過去不太划算。
                <button id="btn-far-stop-plan" class="btn btn-primary btn-sm" type="button">🔀 規劃怎麼到這個站牌</button></div>`
            : ""
        }
        ${rec.next_stops?.length ? `<div class="meta-line">➡️ 上車後下兩站：<strong>${escapeHtml(rec.next_stops.join(" → "))}</strong></div>` : ""}
        <div style="margin-top:6px;font-size:13.5px;font-weight:700;color:${catchColor};">${escapeHtml(rec.catch_text)}</div>
        ${opp ? `<div class="meta-line" style="color:var(--danger-text);margin-top:4px;">❌ 請勿走到對向「${escapeHtml(opp.name)}」（${escapeHtml(opp.address || opp.compass?.label || "反方向")}）</div>` : ""}
        <div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap;">
          <a class="btn btn-primary btn-sm" href="${buildWalkNavUrl(rec.lat, rec.lon, rec.name)}" target="_blank" rel="noopener">🧭 導航去這根對的站牌</a>
          <button id="btn-rec-board-alert" class="btn btn-outline btn-sm" type="button">🔔 此站上車提醒</button>
          <button id="btn-jump-nearest-top" class="btn btn-soft btn-sm" type="button">📍 捲至下方站序</button>
          <button id="btn-lock-on-map" class="btn btn-dark btn-sm" type="button">🗺️ 在地圖鎖定顯示</button>
          <button id="btn-fav-route" class="btn btn-outline btn-sm" type="button">${isFav ? "★ 已收藏路線" : "☆ 收藏路線"}</button>
          <button id="btn-rec-food" class="btn btn-soft btn-sm" type="button">🍜 站旁美食</button>
        </div>
      </div>
    `;
  }

  const timelineHtml = (curDir.stops || [])
    .map((st, idx) => {
      const isNear = rec && st.stop_key === rec.stop_key;
      const stopNo = st.stop_no || idx + 1;
      const busesHtml = (st.buses || []).map((b) => crowdBadgeHtml(b)).join("");
      return `
        <div class="timeline-item ${isNear ? "is-nearest" : ""}">
          <div class="timeline-main">
            ${etaPillHtml(st.eta)}
            <span class="seq-badge">${stopNo}</span>
            <div class="timeline-info">
              <div class="timeline-stop-name">
                <span>${escapeHtml(st.name)}</span>
                ${isNear ? '<span class="dir-badge nearest-pill">📍 目前最近站牌</span>' : ""}
              </div>
              <div class="meta-line" style="margin-top:1px;">
                ${escapeHtml(st.compass?.arrow || "")} ${escapeHtml(st.compass?.label || "")}${st.distance_m !== null ? `・${formatDistance(st.distance_m)}` : ""}${st.address ? `｜${escapeHtml(st.address)}` : ""}
              </div>
              ${busesHtml ? `<div>${busesHtml}</div>` : ""}
            </div>
          </div>
          <div class="timeline-actions">
            <button class="btn btn-soft btn-sm js-stop-board" data-sidx="${idx}" type="button">🔔 上車</button>
            <button class="btn btn-outline btn-sm js-stop-alight" data-sidx="${idx}" type="button">🎯 下車</button>
            <a class="btn btn-soft btn-sm" href="${buildWalkNavUrl(st.lat, st.lon, st.name)}" target="_blank" rel="noopener">導航</a>
          </div>
        </div>
      `;
    })
    .join("");

  pane.innerHTML = `
    ${guideHtml}
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:6px;">
        <strong>全線站序＆車內擁擠度（每 20 秒更新）</strong>
        <div style="display:flex;gap:6px;">
          ${rec ? '<button id="btn-jump-nearest" class="btn btn-outline btn-sm" type="button">📍 跳至最近站</button>' : ""}
          <button id="btn-manual-refresh-bus" class="btn btn-soft btn-sm" type="button">↻ 立即更新</button>
        </div>
      </div>
      <div>${timelineHtml}</div>
    </div>
  `;

  pane.querySelector("#btn-jump-nearest")?.addEventListener("click", () => scrollToNearestStop(pane));
  pane.querySelector("#btn-far-stop-plan")?.addEventListener("click", () => {
    if (!rec) return;
    window.dispatchEvent(
      new CustomEvent("twtf:plan-direct", { detail: { to: { name: `${rec.name}（公車站）`, lat: rec.lat, lon: rec.lon } } })
    );
  });
  pane.querySelector("#btn-jump-nearest-top")?.addEventListener("click", () => scrollToNearestStop(pane));

  pane.querySelector("#btn-manual-refresh-bus")?.addEventListener("click", () => {
    loadAndRenderRouteDetail(false, false);
    showToast("已更新最新公車動態與擁擠度");
  });

  if (scrollNearest) {
    scrollToNearestStop(pane);
  }

  pane.querySelector("#btn-fav-route")?.addEventListener("click", (e) => {
    const added = toggleFavoriteRoute(route.route_key, route.name);
    e.currentTarget.textContent = added ? "★ 已收藏路線" : "☆ 收藏路線";
    renderFavoriteChips();
  });

  pane.querySelector("#btn-lock-on-map")?.addEventListener("click", () => {
    if (onLockMapCb && rec) {
      onLockMapCb({
        routeKey: route.route_key,
        routeName: route.name,
        goBack: curDir.go_back,
        headsign: curDir.label,
        targetStop: rec,
        oppositeStop: opp || null,
      });
    }
  });

  pane.querySelector("#btn-rec-food")?.addEventListener("click", () => {
    if (onOpenFoodCb && rec) {
      state.selectedStop = rec;
      onOpenFoodCb({ label: `🚌 ${rec.name}站旁`, lat: rec.lat, lon: rec.lon });
    }
  });

  pane.querySelector("#btn-rec-board-alert")?.addEventListener("click", () => {
    if (!rec) return;
    openStopBoardingModal({
      routeKey: route.route_key,
      routeName: route.name,
      goBack: curDir.go_back,
      stopKey: rec.stop_key || "",
      stopName: rec.name,
    });
  });

  pane.querySelectorAll(".js-stop-board").forEach((btn) => {
    btn.addEventListener("click", () => {
      const idx = Number(btn.dataset.sidx);
      const st = (curDir.stops || [])[idx];
      if (!st) return;
      openStopBoardingModal({
        routeKey: route.route_key,
        routeName: route.name,
        goBack: curDir.go_back,
        stopKey: st.stop_key || "",
        stopName: st.name,
      });
    });
  });

  pane.querySelectorAll(".js-stop-alight").forEach((btn) => {
    btn.addEventListener("click", () => {
      const idx = Number(btn.dataset.sidx);
      const st = (curDir.stops || [])[idx];
      if (!st) return;
      // Pre-fill nearest upstream bus on this direction if available
      let candidatePlate = "";
      for (let k = idx; k >= 0; k--) {
        const b = (curDir.stops[k]?.buses || [])[0];
        if (b?.bus_id) {
          candidatePlate = b.bus_id;
          break;
        }
      }
      openAlightModal({
        routeKey: route.route_key,
        routeName: route.name,
        destGoBack: curDir.go_back,
        destStopName: st.name,
        destPos: idx,
        destLat: st.lat,
        destLon: st.lon,
        prefillBusId: candidatePlate,
      });
    });
  });
}
