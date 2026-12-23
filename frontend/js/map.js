/** Leaflet Map view, physical stop pins, and anti-wrong-side direction lock */

import {
  apiFetch,
  buildWalkNavUrl,
  crowdBadgeHtml,
  escapeHtml,
  etaPillHtml,
  routesWithClosedFold,
  safeHexColor,
  showToast,
  state,
  toggleFavoriteStop,
  getFavoriteStops,
} from "./api.js";
import { iconSvg } from "./icons.js";
import {
  bearingDeg,
  compassNeedsPermission,
  distanceFromLabel,
  distanceM,
  enableCompass,
  getFreshLocation,
  locationStatusText,
} from "./location.js";

let map = null;
let accuracyCircle = null;
let lockLine = null;
let lockDistanceHistory = [];

const COMPASS_8 = ["北", "東北", "東", "東南", "南", "西南", "西", "西北"];

function compassName(deg) {
  return COMPASS_8[Math.round(deg / 45) % 8];
}

/** Where a target is relative to the way you face: 正前方 / 右前方 / … / 後方. */
function relativeDirection(bearing, heading) {
  const rel = ((bearing - heading + 540) % 360) - 180; // -180..180, + = to the right
  const a = Math.abs(rel);
  if (a <= 25) return { text: "正前方", ok: true };
  const side = rel > 0 ? "右" : "左";
  if (a <= 70) return { text: `${side}前方`, ok: true };
  if (a <= 115) return { text: `${side}邊`, ok: false };
  if (a <= 155) return { text: `${side}後方`, ok: false };
  return { text: "正後方", ok: false };
}

function updateUserHeading() {
  const el = userMarker?.getElement()?.querySelector(".user-cone");
  if (!el) return;
  if (state.heading == null) {
    el.style.display = "none";
    return;
  }
  el.style.display = "block";
  el.style.transform = `rotate(${state.heading}deg)`;
  el.classList.toggle("is-gps", state.headingSource === "gps");
}

/** Live "站牌在你的右前方 120m" line on the lock banner + redraw the walking line. */
function updateLockGuidance() {
  const lock = state.routeLock;
  const el = document.getElementById("lock-guidance");
  if (!lock?.targetStop || !el) return;
  const t = lock.targetStop;
  const dist = Math.round(distanceM(state.userLat, state.userLon, t.lat, t.lon));
  if (lockLine) lockLine.setLatLngs([[state.userLat, state.userLon], [t.lat, t.lon]]);

  if (!state.hasRealGps) {
    el.textContent = "⚠️ 尚未定位，無法判斷你和站牌的相對方向";
    el.className = "lock-guidance is-warn";
    return;
  }
  if (dist <= 25) {
    el.textContent = "🎯 已到站牌附近，確認站牌上的路線號碼與方向";
    el.className = "lock-guidance is-ok";
    return;
  }

  // Getting farther over the last ~30m walked: probably heading the wrong way
  lockDistanceHistory.push({ dist, lat: state.userLat, lon: state.userLon });
  if (lockDistanceHistory.length > 12) lockDistanceHistory.shift();
  const first = lockDistanceHistory[0];
  const walked = distanceM(first.lat, first.lon, state.userLat, state.userLon);
  const gettingFarther = walked >= 30 && dist - first.dist >= 15;

  const bearing = bearingDeg(state.userLat, state.userLon, t.lat, t.lon);
  let text;
  let ok = true;
  if (state.heading != null) {
    const rel = relativeDirection(bearing, state.heading);
    text = `站牌在你的${rel.text}・${dist}m`;
    ok = rel.ok;
  } else {
    text = `站牌在你的${compassName(bearing)}方・${dist}m（拿起手機或走幾步就會顯示前後左右）`;
  }
  if (gettingFarther) {
    text = `⚠️ 距離變遠了（${first.dist}m → ${dist}m），可能走反了・${text}`;
    ok = false;
  }
  el.textContent = gettingFarther ? text : `${ok ? "🧭" : "↩️"} ${text}`;
  el.className = `lock-guidance ${ok ? "is-ok" : "is-warn"}`;
}
let tileLayer = null;
let userMarker = null;
let stopLayerGroup = null;
let lockLayerGroup = null;
let nearbyStops = [];
let activePoleId = null;
let sheetEl = null;
let onOpenRouteCb = null;
let onOpenFoodCb = null;

function createTileLayer(kind) {
  if (kind === "osm") {
    return L.tileLayer("https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png", {
      maxZoom: 19,
      attribution: "&copy; OpenStreetMap &copy; CARTO",
    });
  }
  return L.tileLayer("https://wmts.nlsc.gov.tw/wmts/EMAP/default/GoogleMapsCompatible/{z}/{y}/{x}", {
    maxZoom: 19,
    minZoom: 6,
    attribution: "&copy; 內政部國土測繪中心",
  });
}

export function setMapTileLayer(kind) {
  state.mapLayer = kind;
  localStorage.setItem("twtf_map_layer", kind);
  if (map && tileLayer) {
    map.removeLayer(tileLayer);
    tileLayer = createTileLayer(kind).addTo(map);
  }
}

let sheetMode = "half";
let planPreviewGroup = null;
let activePlanPreview = null;

function setSheetState(mode) {
  if (!sheetEl) return;
  sheetMode = mode;
  sheetEl.style.height = "";
  sheetEl.classList.remove("is-dragging");
  sheetEl.classList.toggle("collapsed", mode === "collapsed");
  sheetEl.classList.toggle("expanded", mode === "expanded");
  sheetEl.dataset.snap = mode === "collapsed" ? "peek" : mode === "expanded" ? "full" : "half";
  const chev = document.getElementById("map-sheet-chev");
  if (chev) {
    chev.textContent = mode === "expanded" ? "▾" : "⌃";
  }
  setTimeout(() => map && map.invalidateSize(), 260);
}

export function initMapModule({ onOpenRoute, onOpenFood, onSwitchTab }) {
  onOpenRouteCb = onOpenRoute;
  onOpenFoodCb = onOpenFood;
  sheetEl = document.getElementById("map-sheet");

  if (!window.L) {
    const mapBox = document.getElementById("leaflet-map");
    if (mapBox) {
      mapBox.innerHTML =
        '<div class="empty-state" style="height:100%;display:flex;align-items:center;justify-content:center;padding:16px;">地圖元件載入失敗，仍可使用下方附近站牌與店家清單</div>';
    }
    return;
  }
  map = L.map("leaflet-map", {
    zoomControl: false,
    attributionControl: true,
  }).setView([state.userLat, state.userLon], 16);

  tileLayer = createTileLayer(state.mapLayer).addTo(map);
  stopLayerGroup = L.layerGroup().addTo(map);
  lockLayerGroup = L.layerGroup().addTo(map);
  planPreviewGroup = L.layerGroup().addTo(map);

  // GPS accuracy halo + "you" dot with a cone showing which way you face / walk
  accuracyCircle = L.circle([state.userLat, state.userLon], {
    radius: 0,
    stroke: false,
    fillColor: "#2563eb",
    fillOpacity: 0.12,
    interactive: false,
  }).addTo(map);
  userMarker = L.marker([state.userLat, state.userLon], {
    icon: L.divIcon({
      className: "",
      html: '<div class="user-loc"><div class="user-cone"></div><div class="user-dot"></div></div>',
      iconSize: [64, 64],
      iconAnchor: [32, 32],
    }),
    zIndexOffset: 900,
    interactive: false,
  }).addTo(map);

  window.addEventListener("twtf:heading", () => {
    updateUserHeading();
    updateLockGuidance();
  });

  const sheetToggle = document.getElementById("map-sheet-toggle");
  let dragState = null;
  let suppressClick = false;

  sheetToggle.addEventListener("pointerdown", (e) => {
    if (window.innerWidth >= 960 || !sheetEl) return;
    if (e.pointerType === "mouse" && e.button !== 0) return;
    const containerH = sheetEl.parentElement?.getBoundingClientRect().height || window.innerHeight;
    const startH = sheetEl.getBoundingClientRect().height;
    dragState = {
      id: e.pointerId,
      startY: e.clientY,
      lastY: e.clientY,
      lastT: performance.now(),
      vy: 0,
      startH,
      containerH,
      moved: false,
    };
    sheetToggle.setPointerCapture?.(e.pointerId);
  });

  sheetToggle.addEventListener("pointermove", (e) => {
    if (!dragState || e.pointerId !== dragState.id || !sheetEl) return;
    const dy = e.clientY - dragState.startY;
    if (!dragState.moved && Math.abs(dy) < 6) return;
    dragState.moved = true;
    const now = performance.now();
    const dt = Math.max(1, now - dragState.lastT);
    dragState.vy = (e.clientY - dragState.lastY) / dt; // px/ms (+ = downwards)
    dragState.lastY = e.clientY;
    dragState.lastT = now;

    sheetEl.classList.add("is-dragging");
    sheetEl.classList.remove("collapsed", "expanded");
    sheetEl.dataset.snap = "dragging";
    const minH = 56;
    const maxH = Math.round(dragState.containerH * 0.84);
    const nextH = Math.max(minH, Math.min(maxH, Math.round(dragState.startH - dy)));
    sheetEl.style.height = `${nextH}px`;
  });

  const finishSheetDrag = (e) => {
    if (!dragState || (e && e.pointerId !== dragState.id) || !sheetEl) return;
    const st = dragState;
    dragState = null;
    try {
      if (e) sheetToggle.releasePointerCapture?.(e.pointerId);
    } catch {
      /* ignore */
    }
    if (!st.moved) return;
    suppressClick = true;
    setTimeout(() => {
      suppressClick = false;
    }, 240);

    const curH = sheetEl.getBoundingClientRect().height;
    const ratio = curH / Math.max(1, st.containerH);
    // Fast flick gesture overrides static position threshold
    if (st.vy < -0.45) {
      setSheetState(sheetMode === "collapsed" ? "half" : "expanded");
    } else if (st.vy > 0.45) {
      setSheetState(sheetMode === "expanded" ? "half" : "collapsed");
    } else if (ratio < 0.24) {
      setSheetState("collapsed");
    } else if (ratio > 0.61) {
      setSheetState("expanded");
    } else {
      setSheetState("half");
    }
  };

  sheetToggle.addEventListener("pointerup", finishSheetDrag);
  sheetToggle.addEventListener("pointercancel", finishSheetDrag);

  sheetToggle.addEventListener("click", () => {
    if (suppressClick || window.innerWidth >= 960) return;
    const next = sheetMode === "half" ? "expanded" : sheetMode === "expanded" ? "collapsed" : "half";
    setSheetState(next);
  });

  window.addEventListener("resize", () => map && map.invalidateSize());

  document.getElementById("btn-locate-me").addEventListener("click", async () => {
    // iPhone only lets a page read the compass after a tap, so ask here
    if (compassNeedsPermission()) {
      const ok = await enableCompass();
      if (!ok) showToast("未允許指南針：走動時仍會依 GPS 顯示方向");
    }
    locateUser(true);
  });

  document.getElementById("btn-search-here").addEventListener("click", () => {
    const center = map.getCenter();
    loadNearbyStops(center.lat, center.lng);
  });

  const qInput = document.getElementById("map-quick-search");
  const placeDropdown = document.getElementById("map-place-results");

  const looksLikeBusRoute = (q) =>
    /^(\d{1,4}[A-Za-z區直副繞延]?|[藍紅綠棕橘小F]\d{1,3}.*|.*幹線|市民小巴.*)$/i.test(q);

  let quickSeq = 0;
  let quickTimer = 0;
  // auto = true while typing: free Photon suggestions + stop/MRT names, never switches tab
  const runQuick = async (auto = false) => {
    const q = qInput.value.trim();
    if (!q || (auto && q.length < 2)) {
      if (auto) placeDropdown.classList.remove("open");
      return;
    }
    if (looksLikeBusRoute(q) && !auto) {
      placeDropdown.classList.remove("open");
      onSwitchTab("bus");
      window.dispatchEvent(new CustomEvent("twtf:search-bus", { detail: { q } }));
      return;
    }

    const mySeq = ++quickSeq;
    if (!auto) {
      placeDropdown.innerHTML = `<div class="suggest-item"><span class="meta-line">正在搜尋地址或店家「${escapeHtml(q)}」...</span></div>`;
      placeDropdown.classList.add("open");
    }

    try {
      const [geoRes, stopRes] = await Promise.allSettled([
        apiFetch(
          `/api/geocode/search?q=${encodeURIComponent(q)}&lat=${state.userLat}&lon=${state.userLon}${auto ? "&autocomplete=1" : ""}`
        ),
        apiFetch(`/api/bus/places/suggest?q=${encodeURIComponent(q)}`),
      ]);
      if (mySeq !== quickSeq) return;
      if (geoRes.status === "rejected" && stopRes.status === "rejected") throw geoRes.reason;
      const stopPlaces = (stopRes.status === "fulfilled" ? stopRes.value?.places || [] : [])
        .filter((p) => Number.isFinite(p.lat) && Number.isFinite(p.lon))
        .slice(0, 3)
        .map((p) => ({ name: p.name, address: p.subtitle || "", lat: p.lat, lon: p.lon, icon: p.type === "mrt" ? "🚇" : "🚌" }));
      const rawPlaces = [...stopPlaces, ...(geoRes.status === "fulfilled" ? geoRes.value?.places || [] : [])];
      const seenKeys = new Set();
      const places = rawPlaces.filter((p) => {
        const key = `${(p.name || "").trim()}|${(p.address || "").trim()}`;
        if (seenKeys.has(key)) return false;
        seenKeys.add(key);
        return true;
      });
      let html = places
        .map(
          (p, idx) => `
        <div class="suggest-item" style="flex-direction:column;align-items:stretch;gap:6px;">
          <div>
            <div style="font-weight:700;">${escapeHtml(p.icon || "📍")} ${escapeHtml(p.name)}</div>
            ${p.address ? `<div class="meta-line" style="margin:0;">${escapeHtml(p.address)}</div>` : ""}
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <a class="btn btn-primary btn-sm" href="${buildWalkNavUrl(p.lat, p.lon, p.name)}" target="_blank" rel="noopener">🧭 導航去這裡</a>
            <button class="btn btn-dark btn-sm js-place-bus" data-idx="${idx}" type="button">🚌 搭公車去</button>
            <button class="btn btn-soft btn-sm js-place-map" data-idx="${idx}" type="button">📍 看附近站牌</button>
          </div>
        </div>
      `
        )
        .join("");

      if (!places.length) {
        html = auto
          ? `<div class="suggest-item"><span class="meta-line">按「搜尋」找更多結果</span></div>`
          : `<div class="suggest-item"><span class="meta-line">找不到「${escapeHtml(q)}」座標，可試加縣市或改搜公車站名</span></div>`;
      }

      html += `
        <div class="suggest-item js-fallback-bus-search" style="background:var(--surface-2);">
          <span style="font-weight:700;color:var(--brand-dark);">🚌 改用「${escapeHtml(q)}」搜公車路線／站牌</span>
          <span style="color:var(--brand);font-weight:700;">›</span>
        </div>
      `;

      if (auto && looksLikeBusRoute(q)) {
        html = `
        <div class="suggest-item js-fallback-bus-search" style="background:var(--surface-2);">
          <span style="font-weight:700;color:var(--brand-dark);">🚌 查公車路線「${escapeHtml(q)}」</span>
          <span style="color:var(--brand);font-weight:700;">›</span>
        </div>` + html.replace(/<div class="suggest-item js-fallback-bus-search"[\s\S]*$/, "");
      }
      placeDropdown.innerHTML = html;
      placeDropdown.classList.add("open");
      placeDropdown.querySelectorAll(".js-place-bus").forEach((btn) => {
        btn.addEventListener("click", () => {
          const p = places[Number(btn.dataset.idx)];
          placeDropdown.classList.remove("open");
          if (p) {
            window.dispatchEvent(
              new CustomEvent("twtf:plan-direct", {
                detail: { to: { name: p.name, lat: p.lat, lon: p.lon } },
              })
            );
          }
        });
      });
      placeDropdown.querySelectorAll(".js-place-map").forEach((btn) => {
        btn.addEventListener("click", () => {
          const p = places[Number(btn.dataset.idx)];
          placeDropdown.classList.remove("open");
          if (p) focusCoordinatesOnMap(p.lat, p.lon);
        });
      });
      placeDropdown.querySelector(".js-fallback-bus-search")?.addEventListener("click", () => {
        placeDropdown.classList.remove("open");
        onSwitchTab("bus");
        window.dispatchEvent(new CustomEvent("twtf:search-bus", { detail: { q } }));
      });
    } catch (err) {
      if (mySeq !== quickSeq || auto) return;
      placeDropdown.innerHTML = `<div class="suggest-item"><span class="meta-line">${escapeHtml(err.message)}</span></div>`;
    }
  };

  document.getElementById("map-quick-search-btn").addEventListener("click", () => {
    clearTimeout(quickTimer);
    runQuick(false);
  });
  qInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      clearTimeout(quickTimer);
      runQuick(false);
    }
  });
  qInput.addEventListener("input", () => {
    clearTimeout(quickTimer);
    quickTimer = setTimeout(() => runQuick(true), 350);
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".map-overlay-top")) {
      placeDropdown.classList.remove("open");
    }
  });

  // Continuous tracking: follow the user's dot; refresh nearby stops after real movement or manual pick,
  // but never re-centre the map under the user's finger after the first fix.
  window.addEventListener("twtf:location", (e) => {
    const { first, manual, error } = e.detail || {};
    if (error || (!state.hasRealGps && !manual)) return;
    if (userMarker) userMarker.setLatLng([state.userLat, state.userLon]);
    if (accuracyCircle) {
      accuracyCircle.setLatLng([state.userLat, state.userLon]);
      accuracyCircle.setRadius(manual ? 0 : Math.min(state.gpsAccuracy || 0, 300));
    }
    updateLockGuidance();
    if (first || manual) {
      if (map) map.setView([state.userLat, state.userLon], 17);
      // Stops shown so far were around the default location: reload around the real or manually picked one
      if (!lastNearbyFromGps || manual) loadNearbyStops(state.userLat, state.userLon);
    } else if (
      nearbyFollowsUser &&
      lastNearbyCenter &&
      distanceFromLastNearby(state.userLat, state.userLon) > NEARBY_RELOAD_MOVE_M &&
      !activePoleId
    ) {
      loadNearbyStops(state.userLat, state.userLon);
    }
  });
}

const NEARBY_RELOAD_MOVE_M = 150;
let lastNearbyCenter = null;
let lastNearbyFromGps = false;
let nearbyFollowsUser = true;

function distanceFromLastNearby(lat, lon) {
  const [lat0, lon0] = lastNearbyCenter;
  const dy = (lat - lat0) * 111320;
  const dx = (lon - lon0) * 111320 * Math.cos((lat0 * Math.PI) / 180);
  return Math.hypot(dx, dy);
}

export function invalidateMapSize() {
  if (map) {
    setTimeout(() => map.invalidateSize(), 80);
  }
}

export async function locateUser(showFeedback = true) {
  // The 📍 button asks for a brand-new fix; the startup call accepts a recent one.
  const ok = await getFreshLocation({ maxAgeMs: showFeedback ? 0 : 60000, timeoutMs: 8000 });
  if (ok && userMarker && map) {
    userMarker.setLatLng([state.userLat, state.userLon]);
    map.setView([state.userLat, state.userLon], 17);
  }
  if (showFeedback) showToast(locationStatusText());
  loadNearbyStops(state.userLat, state.userLon);
}

export async function loadNearbyStops(lat, lon, retryLeft = 1) {
  lastNearbyCenter = [lat, lon];
  // Only auto-refresh while the list is "around me", not after "search this map area"
  nearbyFollowsUser = lat === state.userLat && lon === state.userLon;
  lastNearbyFromGps = nearbyFollowsUser && state.hasRealGps;
  const body = document.getElementById("map-sheet-body");
  const countEl = document.getElementById("map-sheet-count");
  countEl.textContent = "載入中...";
  body.innerHTML = '<div class="skeleton"></div><div class="skeleton" style="margin-top:8px;"></div>';

  try {
    const data = await apiFetch(`/api/bus/nearby?lat=${lat}&lon=${lon}&radius=450`);
    nearbyStops = data.stops || [];
    activePoleId = null;
    renderStopMarkers();
    renderStopsSheet();
    if (data.warning) {
      showToast(`⚠️ ${data.warning}`, 6000);
      if (!nearbyStops.length) {
        countEl.textContent = "查詢受限";
        body.innerHTML = `<div class="empty-state">⚠️ ${escapeHtml(data.warning)}</div>`;
      } else {
        const warnBanner = document.createElement("div");
        warnBanner.className = "mrt-exit-hint";
        warnBanner.style.marginBottom = "8px";
        warnBanner.textContent = `⚠️ ${data.warning}`;
        body.prepend(warnBanner);
      }
    }
  } catch (err) {
    const isAuthErr = err?.status === 401 || err?.status === 429 || String(err?.code || "").startsWith("PIN");
    if (!isAuthErr && retryLeft > 0) {
      setTimeout(() => loadNearbyStops(lat, lon, retryLeft - 1), 1200);
      return;
    }
    countEl.textContent = "載入失敗";
    body.innerHTML = `
      <div class="empty-state">
        <div>${escapeHtml(err.message)}</div>
        <button id="btn-retry-nearby" class="btn btn-outline btn-sm" style="margin-top:10px;" type="button">↻ 重新載入</button>
      </div>`;
    body.querySelector("#btn-retry-nearby")?.addEventListener("click", () => loadNearbyStops(lat, lon, 0));
  }
}

function renderStopMarkers() {
  if (!stopLayerGroup) return;
  stopLayerGroup.clearLayers();

  nearbyStops.forEach((pole) => {
    const isSel = pole.pole_id === activePoleId;
    const arrow = pole.compass?.arrow || "🚌";
    const m = L.marker([pole.lat, pole.lon], {
      icon: L.divIcon({
        className: "",
        html: `<div class="stop-pin ${isSel ? "selected" : ""}">${escapeHtml(arrow)}</div>`,
        iconSize: [30, 30],
        iconAnchor: [15, 15],
      }),
      zIndexOffset: isSel ? 700 : 100,
    });
    m.on("click", () => selectStopOnMap(pole.pole_id));
    m.addTo(stopLayerGroup);
  });
}

export function selectStopOnMap(poleId) {
  const pole = nearbyStops.find((s) => s.pole_id === poleId);
  if (!pole) return;
  activePoleId = poleId;
  state.selectedStop = pole;
  renderStopMarkers();
  if (map) {
    map.panTo([pole.lat, pole.lon]);
  }
  setSheetState("expanded");
  renderStopDetailInSheet(pole);
}

export function focusCoordinatesOnMap(lat, lon) {
  if (map) {
    map.setView([lat, lon], 17);
  }
  loadNearbyStops(lat, lon);
}

export function lockRouteDirectionOnMap(lock) {
  clearPlanPreview(false);
  state.routeLock = lock;
  activePoleId = null;
  state.selectedStop = null;
  renderStopMarkers();
  setSheetState("collapsed");
  renderLockOverlay();
  if (!map || !lock?.targetStop) return;
  const pts = [
    [state.userLat, state.userLon],
    [lock.targetStop.lat, lock.targetStop.lon],
  ];
  if (lock.oppositeStop) {
    pts.push([lock.oppositeStop.lat, lock.oppositeStop.lon]);
  }
  const fitLockedBounds = () => {
    if (!map) return;
    map.invalidateSize();
    const overlay = document.querySelector(".map-overlay-top");
    const overlayH = overlay ? Math.ceil(overlay.getBoundingClientRect().height) : 168;
    const topPad = Math.max(210, overlayH + 56);
    map.fitBounds(pts, {
      paddingTopLeft: [44, topPad],
      paddingBottomRight: [44, 72],
      maxZoom: 17,
    });
  };
  fitLockedBounds();
  setTimeout(fitLockedBounds, 240);
}

export function clearRouteDirectionLock() {
  state.routeLock = null;
  renderLockOverlay();
}

export function clearPlanPreview(hideBanner = true) {
  activePlanPreview = null;
  if (planPreviewGroup) planPreviewGroup.clearLayers();
  if (hideBanner && !state.routeLock) {
    const banner = document.getElementById("map-lock-banner");
    if (banner) banner.style.display = "none";
  }
}

export function previewPlanOnMap(payload) {
  if (!map || !planPreviewGroup || !payload) return;
  state.routeLock = null;
  if (lockLayerGroup) lockLayerGroup.clearLayers();
  planPreviewGroup.clearLayers();
  activePlanPreview = payload;

  const segments = Array.isArray(payload.segments) ? payload.segments : [];
  const waypoints = Array.isArray(payload.waypoints) ? payload.waypoints : [];
  const allPts = [];

  segments.forEach((seg) => {
    if (!Array.isArray(seg.points) || seg.points.length < 2) return;
    const latlngs = seg.points
      .filter((pt) => Number.isFinite(pt[0]) && Number.isFinite(pt[1]))
      .map((pt) => {
        allPts.push([pt[0], pt[1]]);
        return [pt[0], pt[1]];
      });
    if (latlngs.length < 2) return;
    const isWalk = seg.kind === "walk";
    const color = isWalk ? "#6b7280" : safeHexColor(seg.color, "#1d4ed8");
    L.polyline(latlngs, {
      color,
      weight: isWalk ? 3.5 : 5,
      dashArray: isWalk ? "6, 8" : null,
      opacity: isWalk ? 0.8 : 0.92,
    }).addTo(planPreviewGroup);
  });

  waypoints.forEach((wp) => {
    if (!Number.isFinite(wp.lat) || !Number.isFinite(wp.lon)) return;
    allPts.push([wp.lat, wp.lon]);
    const bg =
      wp.role === "origin"
        ? "#059669"
        : wp.role === "dest"
        ? "#dc2626"
        : safeHexColor(wp.color, "#111315");
    L.marker([wp.lat, wp.lon], {
      icon: L.divIcon({
        className: "",
        html: `<div class="plan-preview-pin" style="background:${bg};">${escapeHtml(wp.badge || "●")}</div>`,
        iconSize: [null, 26],
        iconAnchor: [14, 13],
      }),
      zIndexOffset: wp.role === "origin" || wp.role === "dest" ? 960 : 880,
    })
      .bindTooltip(escapeHtml(wp.label || ""), { direction: "top" })
      .addTo(planPreviewGroup);
  });

  setSheetState("collapsed");
  const banner = document.getElementById("map-lock-banner");
  if (banner) {
    banner.style.display = "flex";
    banner.innerHTML = `
      <div style="min-width:0;">
        <div style="font-weight:800;">路線預覽：${escapeHtml(payload.title || "規劃方案")}</div>
        <div style="font-size:12px;opacity:0.88;">${escapeHtml(payload.subtitle || "實線為乘車段・虛線為步行轉乘段")}</div>
      </div>
      <div style="display:flex;gap:6px;flex-shrink:0;">
        <button id="btn-back-to-plan" class="btn btn-primary btn-sm" type="button">返回方案</button>
        <button id="btn-clear-preview" class="btn btn-sm" style="background:rgba(255,255,255,0.18);color:#fff;" type="button">✕</button>
      </div>
    `;
    banner.querySelector("#btn-clear-preview")?.addEventListener("click", () => clearPlanPreview(true));
    banner.querySelector("#btn-back-to-plan")?.addEventListener("click", () => {
      document.querySelector('.nav-btn[data-tab="bus"]')?.click();
    });
  }

  if (allPts.length >= 2) {
    const fit = () => {
      map.invalidateSize();
      map.fitBounds(allPts, { paddingTopLeft: [44, 150], paddingBottomRight: [44, 80], maxZoom: 16 });
    };
    fit();
    setTimeout(fit, 260);
  } else if (allPts.length === 1) {
    map.setView(allPts[0], 16);
  }
}

function renderLockOverlay() {
  const banner = document.getElementById("map-lock-banner");
  if (!lockLayerGroup) return;
  lockLayerGroup.clearLayers();

  const lock = state.routeLock;
  lockLine = null;
  lockDistanceHistory = [];
  if (!lock || !lock.targetStop) {
    banner.style.display = "none";
    return;
  }

  const t = lock.targetStop;
  const opp = lock.oppositeStop;

  banner.style.display = "flex";
  banner.innerHTML = `
    <div style="min-width:0;">
      <div style="font-weight:700;">✅ 鎖定：${escapeHtml(lock.routeName)} ${escapeHtml(lock.headsign)}</div>
      <div style="font-size:12px;opacity:0.9;">請走去「${escapeHtml(t.name)}」${escapeHtml(t.compass?.label || "")}（${escapeHtml(t.address || "綠點位置")}）</div>
      <div id="lock-guidance" class="lock-guidance" aria-live="polite"></div>
    </div>
    <div style="display:flex;gap:6px;flex-shrink:0;">
      <a class="btn btn-primary btn-sm" href="${buildWalkNavUrl(t.lat, t.lon, t.name)}" target="_blank" rel="noopener">導航</a>
      <button id="btn-clear-lock" class="btn btn-sm" style="background:rgba(255,255,255,0.2);color:#fff;" type="button">✕</button>
    </div>
  `;
  banner.querySelector("#btn-clear-lock").addEventListener("click", clearRouteDirectionLock);

  // Dashed walking line from user to exact right-side stop (follows you as you walk)
  lockLine = L.polyline(
    [
      [state.userLat, state.userLon],
      [t.lat, t.lon],
    ],
    { color: "#0b8f5e", weight: 4, dashArray: "8, 8", opacity: 0.9 }
  ).addTo(lockLayerGroup);
  updateLockGuidance();

  L.marker([t.lat, t.lon], {
    icon: L.divIcon({
      className: "",
      html: `<div class="stop-pin target-ok">${escapeHtml(t.compass?.arrow || "✓")}</div>`,
      iconSize: [36, 36],
      iconAnchor: [18, 18],
    }),
    zIndexOffset: 950,
  })
    .bindTooltip(`✅ 正確站牌：${escapeHtml(t.name)}（${escapeHtml(t.compass?.label || "")}）`, { permanent: true, direction: "top" })
    .addTo(lockLayerGroup);

  if (opp && (opp.lat !== t.lat || opp.lon !== t.lon)) {
    L.marker([opp.lat, opp.lon], {
      icon: L.divIcon({
        className: "",
        html: `<div class="stop-pin opposite">✕</div>`,
        iconSize: [30, 30],
        iconAnchor: [15, 15],
      }),
      zIndexOffset: 800,
    })
      .bindTooltip(`❌ 反方向站牌（別走錯這側）`, { permanent: true, direction: "bottom" })
      .addTo(lockLayerGroup);
  }
}

function renderStopsSheet() {
  const titleEl = document.getElementById("map-sheet-title");
  const countEl = document.getElementById("map-sheet-count");
  const body = document.getElementById("map-sheet-body");

  titleEl.textContent = "附近站牌（依馬路兩側分開顯示）";
  countEl.textContent = `找到 ${nearbyStops.length} 根站牌`;

  if (!nearbyStops.length) {
    body.innerHTML = `<div class="empty-state">450 公尺內找不到附近公車站牌，可移動地圖後按右上角 🔄 重搜。</div>`;
    return;
  }

  body.innerHTML = nearbyStops
    .map((pole) => {
      const topRoutes = (pole.routes || []).slice(0, 4);
      const hasOpp = (pole.opposite_poles || []).length > 0;
      return `
        <div class="card" style="margin-bottom:10px;">
          <div class="stop-card-head">
            <div>
              <div class="stop-title">
                <span>${escapeHtml(pole.name)}</span>
                <span class="dir-badge">${escapeHtml(pole.compass?.arrow || "")} ${escapeHtml(pole.compass?.label || "")}</span>
              </div>
              <div class="meta-line">
                📍 ${escapeHtml(distanceFromLabel())} ${pole.distance_m}m（走路約 ${pole.walk_min} 分）${pole.address ? `｜${escapeHtml(pole.address)}` : ""}
              </div>
              ${hasOpp ? `<div class="meta-line" style="color:var(--danger-text);">⚠️ 對向另有同名站牌，請確認下個經過站或按路線鎖定</div>` : ""}
            </div>
            <button class="btn btn-soft btn-sm js-open-pole" data-pole="${escapeHtml(pole.pole_id)}" type="button">展開</button>
          </div>
          <div style="margin-top:8px;">
            ${topRoutes
              .map(
                (r) => `
              <div class="route-row js-open-route" data-route="${escapeHtml(r.route_key)}" data-gb="${escapeHtml(r.go_back)}">
                <div style="display:flex;align-items:center;gap:8px;min-width:0;">
                  <span class="route-num">${escapeHtml(r.route_name)}</span>
                  <div style="min-width:0;">
                    <div style="font-weight:600;font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">往 ${escapeHtml(r.headsign)}</div>
                    ${r.next_stops?.length ? `<div class="meta-line" style="margin:0;">下兩站：${escapeHtml(r.next_stops.join(" → "))}</div>` : ""}
                    ${r.approaching_bus ? `<div>${crowdBadgeHtml(r.approaching_bus)}</div>` : ""}
                  </div>
                </div>
                ${etaPillHtml(r.eta)}
              </div>
            `
              )
              .join("")}
          </div>
          <div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap;">
            <a class="btn btn-dark btn-sm" href="${buildWalkNavUrl(pole.lat, pole.lon, pole.name)}" target="_blank" rel="noopener">${iconSvg("locate", 14)} 步行導航</a>
            <button class="btn btn-soft btn-sm js-pole-direct" data-pole="${escapeHtml(pole.pole_id)}" type="button">${iconSvg("route", 14)} 從這站規劃</button>
            <button class="btn btn-outline btn-sm js-pole-food" data-pole="${escapeHtml(pole.pole_id)}" type="button">${iconSvg("utensils", 14)} 站旁美食</button>
          </div>
        </div>
      `;
    })
    .join("");

  bindSheetActions(body);
}

function renderStopDetailInSheet(pole) {
  const titleEl = document.getElementById("map-sheet-title");
  const countEl = document.getElementById("map-sheet-count");
  const body = document.getElementById("map-sheet-body");

  const isFav = getFavoriteStops().some((s) => s.pole_id === pole.pole_id);
  titleEl.textContent = `${pole.name}（${pole.compass?.label || ""}）`;
  countEl.textContent = `${pole.routes.length} 條路線`;

  const oppHtml = (pole.opposite_poles || [])
    .map(
      (op) => `
      <button class="btn btn-outline btn-sm js-switch-opp" data-pole="${escapeHtml(op.pole_id)}" type="button">
        ⇄ 切到對向（${escapeHtml(op.compass?.label || "")}${op.address ? `・${escapeHtml(op.address)}` : ""}・${op.route_count}線）
      </button>
    `
    )
    .join("");

  body.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:10px;flex-wrap:wrap;">
      <button id="btn-back-all-poles" class="btn btn-soft btn-sm" type="button">← 返回附近站牌</button>
      <div style="display:flex;gap:6px;">
        <button id="btn-fav-pole" class="btn btn-outline btn-sm" type="button">${isFav ? "★ 已收藏站牌" : "☆ 收藏站牌"}</button>
        <a class="btn btn-primary btn-sm" href="${buildWalkNavUrl(pole.lat, pole.lon, pole.name)}" target="_blank" rel="noopener">🧭 導航至此站牌</a>
      </div>
    </div>

    <div class="card card-guide" style="margin-bottom:10px;">
      <div class="stop-title">
        <span>${escapeHtml(pole.name)}</span>
        <span class="dir-badge">${escapeHtml(pole.compass?.arrow || "")} ${escapeHtml(pole.compass?.label || "")}</span>
      </div>
      <div class="meta-line">📍 位置：${escapeHtml(pole.address || `${pole.lat.toFixed(5)}, ${pole.lon.toFixed(5)}`)}</div>
      <div class="meta-line">🚶 距離目前位置 ${pole.distance_m} 公尺（步行約 ${pole.walk_min} 分鐘）</div>
      <div style="display:flex;gap:8px;margin-top:8px;flex-wrap:wrap;">
        <button class="btn btn-primary btn-sm js-pole-direct" data-pole="${escapeHtml(pole.pole_id)}" type="button">🔀 從這站去哪裡</button>
        <button class="btn btn-soft btn-sm js-pole-food" data-pole="${escapeHtml(pole.pole_id)}" type="button">🍜 查此站牌周邊美食</button>
        ${oppHtml}
      </div>
    </div>

    <div class="card">
      <div style="font-weight:700;margin-bottom:4px;">經由這根站牌的路線（點路線可鎖定方向）</div>
      ${routesWithClosedFold(
        pole.routes,
          (r) => `
        <div class="route-row js-open-route" data-route="${escapeHtml(r.route_key)}" data-gb="${escapeHtml(r.go_back)}">
          <div style="display:flex;align-items:center;gap:8px;min-width:0;">
            <span class="route-num">${escapeHtml(r.route_name)}</span>
            <div style="min-width:0;">
              <div style="font-weight:600;">往 ${escapeHtml(r.headsign)}</div>
              ${r.next_stops?.length ? `<div class="meta-line" style="margin:0;">接下來經過：${escapeHtml(r.next_stops.join(" → "))}</div>` : ""}
              ${r.approaching_bus ? `<div>${crowdBadgeHtml(r.approaching_bus)}</div>` : ""}
            </div>
          </div>
          ${etaPillHtml(r.eta)}
        </div>
      `
      )}
    </div>
  `;

  body.querySelector("#btn-back-all-poles").addEventListener("click", () => {
    activePoleId = null;
    renderStopMarkers();
    renderStopsSheet();
  });

  body.querySelector("#btn-fav-pole").addEventListener("click", (e) => {
    const added = toggleFavoriteStop(pole);
    e.currentTarget.textContent = added ? "★ 已收藏站牌" : "☆ 收藏站牌";
  });

  body.querySelectorAll(".js-switch-opp").forEach((btn) => {
    btn.addEventListener("click", () => {
      const targetId = btn.dataset.pole;
      if (nearbyStops.some((s) => s.pole_id === targetId)) {
        selectStopOnMap(targetId);
      } else {
        showToast("對向站牌不在目前清單中，請擴大範圍重搜");
      }
    });
  });

  bindSheetActions(body);
}

function bindSheetActions(container) {
  container.querySelectorAll(".js-open-pole").forEach((btn) => {
    btn.addEventListener("click", () => selectStopOnMap(btn.dataset.pole));
  });
  container.querySelectorAll(".js-open-route").forEach((row) => {
    row.addEventListener("click", () => {
      const rk = row.dataset.route || "";
      if (rk.startsWith("TDX:")) {
        showToast("外縣市公車即時到站已顯示於上方（詳細站序與下車提醒目前僅支援雙北）");
        return;
      }
      if (onOpenRouteCb) onOpenRouteCb(rk, row.dataset.gb);
    });
  });
  container.querySelectorAll(".js-pole-food").forEach((btn) => {
    btn.addEventListener("click", () => {
      const pole = nearbyStops.find((s) => s.pole_id === btn.dataset.pole) || state.selectedStop;
      if (pole && onOpenFoodCb) {
        state.selectedStop = pole;
        onOpenFoodCb({ label: `🚌 ${pole.name}站牌旁`, lat: pole.lat, lon: pole.lon });
      }
    });
  });
  container.querySelectorAll(".js-pole-direct").forEach((btn) => {
    btn.addEventListener("click", () => {
      const pole = nearbyStops.find((s) => s.pole_id === btn.dataset.pole) || state.selectedStop;
      if (pole) {
        state.selectedStop = pole;
        window.dispatchEvent(
          new CustomEvent("twtf:plan-direct", {
            detail: { from: { name: pole.name, lat: pole.lat, lon: pole.lon } },
          })
        );
      }
    });
  });
}
