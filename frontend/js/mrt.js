/** MRT station list, TDX live arrivals, and nearby 280m bus transfer view */

import {
  apiFetch,
  buildWalkNavUrl,
  crowdBadgeHtml,
  escapeHtml,
  etaPillHtml,
  routesWithClosedFold,
  showToast,
  state,
} from "./api.js";

const SYSTEMS = [
  { id: "TRTC", name: "台北捷運" },
  { id: "TYMC", name: "桃園機捷" },
  { id: "TMRT", name: "台中捷運" },
  { id: "KRTC", name: "高雄捷運" },
  { id: "KLRT", name: "高雄輕軌" },
];

let activeSystem = "TRTC";
let activeStationUid = null;
let showAllStations = false; // reset when switching system
let mrtTimer = null;
let onOpenRouteCb = null;
let onOpenFoodCb = null;

export function initMrtModule({ onOpenRoute, onOpenFood }) {
  onOpenRouteCb = onOpenRoute;
  onOpenFoodCb = onOpenFood;

  const tabsEl = document.getElementById("mrt-system-tabs");
  tabsEl.innerHTML = SYSTEMS.map(
    (s) =>
      `<button class="system-tab ${s.id === activeSystem ? "active" : ""}" data-sys="${s.id}" type="button">${s.name}</button>`
  ).join("");

  const searchInput = document.getElementById("mrt-search-input");

  tabsEl.querySelectorAll(".system-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (btn.dataset.sys !== activeSystem) {
        searchInput.value = "";
      }
      activeSystem = btn.dataset.sys;
      showAllStations = false;
      tabsEl.querySelectorAll(".system-tab").forEach((b) => b.classList.toggle("active", b === btn));
      showStationListPane();
      loadStationList();
    });
  });

  searchInput.addEventListener("input", () => loadStationList());

  document.getElementById("mrt-back-btn").addEventListener("click", showStationListPane);
  loadStationList();
}

export function stopMrtAutoRefresh() {
  if (mrtTimer) {
    clearInterval(mrtTimer);
    mrtTimer = null;
  }
}

function showStationListPane() {
  stopMrtAutoRefresh();
  activeStationUid = null;
  document.getElementById("mrt-list-pane").style.display = "flex";
  document.getElementById("mrt-detail-pane").style.display = "none";
  document.getElementById("mrt-back-btn").style.display = "none";
  document.getElementById("mrt-system-tabs").style.display = "flex";
}

export async function loadStationList() {
  const listEl = document.getElementById("mrt-station-list");
  const q = document.getElementById("mrt-search-input").value.trim();
  listEl.innerHTML = '<div class="skeleton"></div>';

  try {
    const data = await apiFetch(
      `/api/mrt/stations?system=${encodeURIComponent(activeSystem)}&lat=${state.userLat}&lon=${state.userLon}&q=${encodeURIComponent(q)}`
    );
    const stations = data.stations || [];
    if (!stations.length) {
      listEl.innerHTML = `<div class="empty-state">找不到符合條件的捷運站</div>`;
      return;
    }

    // Without a search, the nearest 5 stations are what matters; the rest on request
    const NEAR_COUNT = 5;
    const folded = !q && !showAllStations && stations.length > NEAR_COUNT && stations[0].distance_m != null;
    const visible = folded ? stations.slice(0, NEAR_COUNT) : stations;
    listEl.innerHTML = visible
      .map((st) => {
        const codesHtml = (st.codes || [])
          .map(
            (c) =>
              `<span class="mrt-code-badge" style="background:${escapeHtml(c.color)};color:${c.line === "Y" ? "#16242b" : "#fff"};">${escapeHtml(c.code)}</span>`
          )
          .join("");
        return `
          <div class="card js-open-mrt" data-sys="${escapeHtml(st.system)}" data-uid="${escapeHtml(st.uid)}" style="margin-bottom:8px;cursor:pointer;">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;">
              <div>
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                  ${codesHtml}
                  <strong style="font-size:16px;">${escapeHtml(st.name)}</strong>
                </div>
                ${st.distance_m !== null ? `<div class="meta-line">📍 ${st.distance_m >= 1000 ? `${(st.distance_m / 1000).toFixed(1)} 公里` : `${st.distance_m}m`}${st.walk_min <= 25 ? `（走路約 ${st.walk_min} 分）` : ""}</div>` : ""}
              </div>
              <span style="color:var(--brand);font-weight:700;">進站＆轉乘 ›</span>
            </div>
          </div>
        `;
      })
      .join("") +
      (folded
        ? `<button id="btn-mrt-show-all" class="btn btn-soft" style="width:100%;margin-top:4px;" type="button">顯示更多車站（共 ${stations.length} 站）▾</button>`
        : "");

    listEl.querySelectorAll(".js-open-mrt").forEach((card) => {
      card.addEventListener("click", () => openMrtStation(card.dataset.sys, card.dataset.uid));
    });
    listEl.querySelector("#btn-mrt-show-all")?.addEventListener("click", () => {
      showAllStations = true;
      loadStationList();
    });
  } catch (err) {
    listEl.innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
  }
}

export async function openMrtStation(system, uid) {
  activeSystem = system;
  activeStationUid = uid;
  document.getElementById("mrt-list-pane").style.display = "none";
  document.getElementById("mrt-detail-pane").style.display = "flex";
  document.getElementById("mrt-back-btn").style.display = "inline-flex";
  document.getElementById("mrt-system-tabs").style.display = "none";
  document.getElementById("mrt-detail-pane").innerHTML = '<div class="skeleton"></div>';

  await loadAndRenderStationDetail(false);

  stopMrtAutoRefresh();
  mrtTimer = setInterval(() => {
    if (
      !document.hidden &&
      activeStationUid &&
      document.getElementById("view-mrt").classList.contains("active")
    ) {
      loadAndRenderStationDetail(true);
    }
  }, 20000);
}

document.addEventListener("visibilitychange", () => {
  if (
    !document.hidden &&
    activeStationUid &&
    document.getElementById("view-mrt")?.classList.contains("active")
  ) {
    loadAndRenderStationDetail(true);
  }
});

async function loadAndRenderStationDetail(silent) {
  if (!activeStationUid) return;
  const pane = document.getElementById("mrt-detail-pane");
  try {
    const data = await apiFetch(
      `/api/mrt/station/${encodeURIComponent(activeSystem)}/${encodeURIComponent(activeStationUid)}`
    );
    const st = data.station;
    state.selectedMrt = st;

    const codesHtml = (st.codes || [])
      .map(
        (c) =>
          `<span class="mrt-code-badge" style="background:${escapeHtml(c.color)};color:${c.line === "Y" ? "#16242b" : "#fff"};">${escapeHtml(c.code)}</span>`
      )
      .join("");

    let arrivalsHtml = "";
    if (!data.tdx_configured) {
      arrivalsHtml = `
        <div class="status-banner warning">
          尚未連線捷運即時動態服務，暫時無法顯示列車倒數（下方「出口周邊公車站牌即時到站」仍可正常使用）。
        </div>
      `;
    } else if (data.tdx_error) {
      arrivalsHtml = `<div class="status-banner warning">${escapeHtml(data.tdx_error)}</div>`;
    } else if (!data.arrivals?.length) {
      arrivalsHtml = `<div class="meta-line">目前無列車進站動態（或非營運時段）</div>`;
    } else if (data.line_groups?.length) {
      // One block per line, both directions always shown, soonest train first
      const hasEstimated = data.arrivals.some((a) => a.estimated);
      arrivalsHtml =
        data.line_groups
          .map(
            (g) => `
          <div class="mrt-line-group">
            ${g.directions
              .map((d) => {
                const first = d.trains[0];
                const where =
                  first && first.stops_away > 0 && first.train_station
                    ? `列車在 ${escapeHtml(first.train_station)}（距 ${first.stops_away} 站）`
                    : first && first.stops_away === 0
                    ? "列車正在本站進站"
                    : "";
                return `
              <div class="mrt-dir-row">
                <span class="mrt-code-badge" style="background:${escapeHtml(g.line_color)};color:${g.line_id === "Y" ? "#16242b" : "#fff"};">${escapeHtml(g.line_id)}</span>
                <div class="mrt-dir-main">
                  <div class="mrt-dir-label">${escapeHtml(d.label)}</div>
                  ${where ? `<div class="meta-line" style="margin:0;">${where}</div>` : ""}
                </div>
                <div class="mrt-dir-etas">
                  ${d.trains.length ? d.trains.map((t) => etaPillHtml(t.eta)).join("") : `<span class="meta-line" style="margin:0;">暫無進站列車</span>`}
                </div>
              </div>`;
              })
              .join("")}
          </div>`
          )
          .join("") +
        (hasEstimated
          ? `<div class="meta-line" style="margin-top:6px;">ℹ️ 未進站的列車由上游即時位置推估到站時間（每 20 秒自動更新）。</div>`
          : "");
    } else {
      const hasEstimated = data.arrivals.some((a) => a.estimated);
      arrivalsHtml =
        data.arrivals
          .map((a) => {
            const subLine =
              a.stops_away > 0 && a.train_station
                ? `<div class="meta-line" style="margin:0;">目前列車在 ${escapeHtml(a.train_station)}（距 ${a.stops_away} 站）</div>`
                : a.stops_away === 0 && a.train_station
                ? `<div class="meta-line" style="margin:0;">列車正在本站進站</div>`
                : "";
            return `
          <div class="route-row" style="cursor:default;">
            <div style="display:flex;align-items:center;gap:10px;min-width:0;">
              ${etaPillHtml(a.eta)}
              <span class="mrt-code-badge" style="background:${escapeHtml(a.line_color)};color:${a.line_id === "Y" ? "#16242b" : "#fff"};">${escapeHtml(a.line_id)}</span>
              <div style="min-width:0;">
                <div style="font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(a.trip_headsign)}</div>
                ${subLine}
              </div>
            </div>
          </div>
        `;
          })
          .join("") +
        (hasEstimated
          ? `<div class="meta-line" style="margin-top:6px;">ℹ️ 台北捷運 TDX 僅提供各站進站列車位置，未進站時由上游即時列車推估約略到站時間（每 20 秒自動更新）。</div>`
          : "");
    }

    const busStops = data.nearby_bus_stops || [];
    const poleCardHtml = (pole) => `
          <div class="card" style="margin-top:8px;">
            <div class="stop-card-head">
              <div>
                <div class="stop-title">
                  <span>${escapeHtml(pole.name)}</span>
                  <span class="dir-badge">${escapeHtml(pole.compass?.arrow || "")} ${escapeHtml(pole.compass?.label || "")}</span>
                </div>
                <div class="meta-line">${pole.address ? `📍 站牌位置：${escapeHtml(pole.address)}（距捷運站 ${pole.distance_m}m）` : `📍 距捷運站 ${pole.distance_m}m`}</div>
              </div>
              <a class="btn btn-dark btn-sm" href="${buildWalkNavUrl(pole.lat, pole.lon, pole.name)}" target="_blank" rel="noopener">導航</a>
            </div>
            <div style="margin-top:6px;">
              ${routesWithClosedFold(
                pole.routes,
                (r) => `
                <div class="route-row js-mrt-bus-route" data-route="${escapeHtml(r.route_key)}" data-gb="${escapeHtml(r.go_back)}">
                  <div style="display:flex;align-items:center;gap:8px;min-width:0;">
                    <span class="route-num">${escapeHtml(r.route_name)}</span>
                    <div style="min-width:0;">
                      <div style="font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">往 ${escapeHtml(r.headsign)}</div>
                      ${r.approaching_bus ? `<div>${crowdBadgeHtml(r.approaching_bus)}</div>` : ""}
                    </div>
                  </div>
                  ${etaPillHtml(r.eta)}
                </div>
              `,
                5
              )}
            </div>
          </div>
        `;
    // Nearest 3 poles open; the rest folded so the page isn't a 12-card scroll
    const NEAR_POLES = 3;
    const busHtml = busStops.length
      ? busStops.slice(0, NEAR_POLES).map(poleCardHtml).join("") +
        (busStops.length > NEAR_POLES
          ? `<details class="routes-fold mrt-more-poles"><summary>另 ${busStops.length - NEAR_POLES} 個較遠的站牌（點擊展開）</summary>${busStops
              .slice(NEAR_POLES)
              .map(poleCardHtml)
              .join("")}</details>`
          : "")
      : `<div class="meta-line">此捷運站 280m 內無雙北開放資料公車站牌（外縣市捷運轉乘公車需搭配 TDX）。</div>`;

    pane.innerHTML = `
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            ${codesHtml}
            <strong style="font-size:19px;">${escapeHtml(st.name)}</strong>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            <a class="btn btn-outline btn-sm" href="${buildWalkNavUrl(st.lat, st.lon, st.name + "捷運站")}" target="_blank" rel="noopener">🧭 導航去捷運站</a>
            <button id="btn-mrt-direct-bus" class="btn btn-soft btn-sm" type="button">🔀 查公車到這站</button>
            <button id="btn-mrt-food" class="btn btn-primary btn-sm" type="button">🍜 附近美食</button>
          </div>
        </div>
      </div>

      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
          <strong>🚇 進站動態</strong>
          <button id="btn-mrt-refresh" class="btn btn-soft btn-sm" type="button">↻ 更新</button>
        </div>
        ${arrivalsHtml}
      </div>

      <div>
        <div style="font-weight:700;padding:4px 2px;">🚌 捷運站附近公車站牌即時進站（280m 內・依方向分開）</div>
        ${busHtml}
      </div>
    `;

    pane.querySelector("#btn-mrt-refresh")?.addEventListener("click", () => {
      loadAndRenderStationDetail(false);
      showToast("已更新捷運與轉乘公車動態");
    });

    pane.querySelector("#btn-mrt-food")?.addEventListener("click", () => {
      if (onOpenFoodCb) {
        onOpenFoodCb({ label: `🚇 ${st.name}站周邊`, lat: st.lat, lon: st.lon });
      }
    });

    pane.querySelector("#btn-mrt-direct-bus")?.addEventListener("click", () => {
      window.dispatchEvent(
        new CustomEvent("twtf:plan-direct", {
          detail: { to: { name: `捷運${st.name}站`, lat: st.lat, lon: st.lon } },
        })
      );
    });

    pane.querySelectorAll(".js-mrt-bus-route").forEach((row) => {
      row.addEventListener("click", () => {
        if (onOpenRouteCb) onOpenRouteCb(row.dataset.route, row.dataset.gb);
      });
    });
  } catch (err) {
    if (!silent) {
      pane.innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    }
  }
}
