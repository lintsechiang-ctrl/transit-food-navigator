/** Single bus route search, favorite route chips, and anti-wrong-side stop sequence timeline */

import {
  apiFetch,
  buildWalkNavUrl,
  crowdBadgeHtml,
  escapeHtml,
  etaPillHtml,
  formatDistance,
  getFavoriteRoutes,
  showToast,
  state,
  toggleFavoriteRoute,
} from "./api.js";
import { openAlightModal, openStopBoardingModal } from "./alerts.js";
import { iconSvg } from "./icons.js";
import {
  distanceFromLabel,
  getFreshLocation,
  locationIsDefault,
  locationStatusText,
  pickLocationButtonHtml,
} from "./location.js";

const FAR_STOP_M = 1500;
const DEFAULT_CHIPS = [
  { route_key: "TPE:15173", name: "912" },
  { route_key: "TPE:16111", name: "307" },
  { route_key: "TPE:10422", name: "617" },
];

let activeRouteKey = null;
let activeGoBack = "0";
let activeBoardStopKey = ""; // boarding stop of the plan this page was opened from
let returnModeFromDetail = "direct";
let routeSearchSeq = 0;
let routeDetailSeq = 0;
let lastRouteDetailData = null;

let deps = {
  getCurrentMode: () => "direct",
  setBusMode: () => {},
  startRouteTimer: () => {},
  onLockMap: null,
  onOpenFood: null,
};

export function configureBusRouteDetail(nextDeps) {
  deps = { ...deps, ...nextDeps };
}

export function getActiveRouteKey() {
  return activeRouteKey;
}

export function clearActiveRoute() {
  activeRouteKey = null;
}

export function getReturnModeFromDetail() {
  return returnModeFromDetail;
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
        `<button class="chip js-chip-route" data-q="${escapeHtml(r.name)}" data-key="${escapeHtml(r.route_key || "")}" type="button">${iconSvg("bus", 13)}<span>${escapeHtml(r.name)}</span></button>`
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
    pinned.innerHTML = `<span style="font-size:12px;color:var(--text-muted);font-weight:700;align-self:center;flex-shrink:0;">常用路線：</span>${chipsMarkup}`;
    pinned.querySelectorAll(".js-chip-route").forEach((ch) => {
      ch.addEventListener("click", () => {
        if (ch.dataset.key) {
          openBusRoute(ch.dataset.key, "auto", "direct");
        } else {
          deps.setBusMode("route");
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
            <span style="color:var(--text-muted);font-weight:700;font-size:13px;">查看 ›</span>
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
            <span style="color:var(--text-muted);font-weight:700;font-size:13px;">地圖 ›</span>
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

export async function openBusRoute(routeKey, preferredGoBack = "auto", returnTo = null, boardStopKey = "") {
  returnModeFromDetail = returnTo || deps.getCurrentMode() || "route";
  activeRouteKey = routeKey;
  activeGoBack = preferredGoBack || "auto";
  activeBoardStopKey = boardStopKey || "";
  lastRouteDetailData = null;

  document.getElementById("bus-mode-switch").style.display = "none";
  document.getElementById("bus-direct-pane").style.display = "none";
  document.getElementById("bus-search-pane").style.display = "none";
  document.getElementById("bus-detail-pane").style.display = "flex";
  document.getElementById("bus-back-btn").style.display = "inline-flex";
  document.getElementById("bus-detail-pane").innerHTML = '<div class="skeleton"></div>';

  await getFreshLocation({ maxAgeMs: 60000, timeoutMs: 4000 });
  await loadAndRenderRouteDetail(false, true);
  deps.startRouteTimer();
}

function scrollToNearestStop(pane) {
  const nearestEl = pane?.querySelector(".timeline-item.is-nearest");
  if (!nearestEl) return;
  requestAnimationFrame(() => {
    setTimeout(() => {
      nearestEl.scrollIntoView({ behavior: "smooth", block: "center" });
    }, 60);
  });
}

export async function loadAndRenderRouteDetail(silent = false, scrollNearest = false, useCachedForTab = false) {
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

  // Opened from a plan: guide to the stop the plan boards at, not the one nearest to the user
  const boardStop = activeBoardStopKey
    ? (curDir.stops || []).find((s) => s.stop_key === activeBoardStopKey)
    : null;
  const rec = boardStop || curDir.recommended_stop;
  const opp = boardStop ? null : curDir.opposite_stop;
  const isFav = getFavoriteRoutes().some((r) => r.route_key === route.route_key);

  let guideHtml = "";
  if (rec) {
    const catchColor =
      rec.catch_status === "ok"
        ? "var(--ok-text)"
        : rec.catch_status === "hurry"
        ? "var(--warn-text)"
        : rec.catch_status === "missed"
        ? "var(--danger-text)"
        : "var(--text-muted)";

    guideHtml = `
      <div class="card card-guide">
        <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;">
          <div>
            <div style="font-size:12px;font-weight:700;color:var(--ok-text);">${boardStop ? "方案的上車站" : "防走錯方向・最近正確站牌"}</div>
            <div class="stop-title" style="margin-top:2px;">
              <span>${escapeHtml(rec.name)}</span>
              <span class="dir-badge">${escapeHtml(rec.compass?.arrow || "")} ${escapeHtml(rec.compass?.label || "")}</span>
            </div>
          </div>
          ${etaPillHtml(rec.eta)}
        </div>
        <div class="meta-line">站牌位置：${escapeHtml(rec.address || "請見地圖綠點位置")}${rec.distance_m != null ? `・${escapeHtml(distanceFromLabel())} ${formatDistance(rec.distance_m)}` : ""}</div>
        ${locationIsDefault() && !boardStop ? `<div class="loc-status is-warn">${escapeHtml(locationStatusText())}・「最近站牌」是依預設位置算的 ${pickLocationButtonHtml()}</div>` : ""}
        ${
          !boardStop && rec.distance_m != null && rec.distance_m > FAR_STOP_M
            ? `<div class="loc-status is-warn far-stop-hint">最近的站牌也要 ${formatDistance(rec.distance_m)}，走過去不太划算。
                <button id="btn-far-stop-plan" class="btn btn-primary btn-sm" type="button">規劃怎麼到這個站牌</button></div>`
            : ""
        }
        ${rec.next_stops?.length ? `<div class="meta-line">上車後下兩站：<strong>${escapeHtml(rec.next_stops.join(" → "))}</strong></div>` : ""}
        ${boardStop ? "" : `<div style="margin-top:6px;font-size:13.5px;font-weight:700;color:${catchColor};">${escapeHtml(rec.catch_text)}</div>`}
        ${opp ? `<div class="meta-line" style="color:var(--danger-text);margin-top:4px;">請勿走到對向「${escapeHtml(opp.name)}」（${escapeHtml(opp.address || opp.compass?.label || "反方向")}）</div>` : ""}
        <div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap;">
          <a class="btn btn-primary btn-sm" href="${buildWalkNavUrl(rec.lat, rec.lon, rec.name)}" target="_blank" rel="noopener">導航去此站牌</a>
          <button id="btn-lock-on-map" class="btn btn-outline btn-sm" type="button">地圖鎖定方向</button>
          <button id="btn-rec-board-alert" class="btn btn-soft btn-sm" type="button">上車提醒</button>
          <button id="btn-jump-nearest-top" class="btn btn-soft btn-sm" type="button">捲至下方站序</button>
          <button id="btn-fav-route" class="btn btn-outline btn-sm" type="button">${isFav ? "★ 已收藏路線" : "☆ 收藏路線"}</button>
          <button id="btn-rec-food" class="btn btn-soft btn-sm" type="button">站旁美食</button>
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
                ${isNear ? `<span class="dir-badge nearest-pill">${boardStop ? "方案上車站" : "目前最近站牌"}</span>` : ""}
              </div>
              <div class="meta-line" style="margin-top:1px;">
                ${escapeHtml(st.compass?.arrow || "")} ${escapeHtml(st.compass?.label || "")}${st.distance_m !== null ? `・${formatDistance(st.distance_m)}` : ""}${st.address ? `｜${escapeHtml(st.address)}` : ""}
              </div>
              ${busesHtml ? `<div>${busesHtml}</div>` : ""}
            </div>
          </div>
          <div class="timeline-actions">
            <button class="btn btn-soft btn-sm js-stop-board" data-sidx="${idx}" type="button">上車提醒</button>
            <button class="btn btn-outline btn-sm js-stop-alight" data-sidx="${idx}" type="button">下車提醒</button>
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
          ${rec ? '<button id="btn-jump-nearest" class="btn btn-outline btn-sm" type="button">' + (boardStop ? "跳至上車站" : "跳至最近站") + "</button>" : ""}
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
    if (deps.onLockMap && rec) {
      deps.onLockMap({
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
    if (deps.onOpenFood && rec) {
      state.selectedStop = rec;
      deps.onOpenFood({ label: `${rec.name}站旁`, lat: rec.lat, lon: rec.lon });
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
