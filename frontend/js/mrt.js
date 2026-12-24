/** MRT station list, TDX live arrivals, and nearby 280m bus transfer view */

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
} from "./api.js";
import { showTransitAlerts } from "./transit-alerts.js";

const SYSTEMS = [
  { id: "TRTC", name: "台北捷運" },
  { id: "TYMC", name: "桃園機捷" },
  { id: "TMRT", name: "台中捷運" },
  { id: "KRTC", name: "高雄捷運" },
  { id: "KLRT", name: "高雄輕軌" },
  { id: "NTDLRT", name: "淡海輕軌" },
  { id: "NTALRT", name: "安坑輕軌" },
  { id: "THSR", name: "台灣高鐵" },
  { id: "TRA", name: "台鐵" },
];

const isRailSystem = (sys) => sys === "THSR" || sys === "TRA";
const railCatalogCache = { THSR: null, TRA: null };
const railOdState = {
  THSR: { origin: "1000", dest: "1040", date: "", expressOnly: false }, // 台北 -> 台中
  TRA: { origin: "1000", dest: "3300", date: "", expressOnly: false },  // 台北 -> 台中
};

// Official transfer tips for all 12 THSR stations (many are outside city centers)
export const THSR_TRANSFER_HINTS = {
  "0990": { text: "三鐵共構：可轉乘台北捷運板南線（BL22）與台鐵南港站", link: { kind: "mrt", sys: "TRTC", uid: "BL22", label: "🚇 看北捷南港站" } },
  "1000": { text: "四鐵共構：可轉乘台北捷運紅／藍線、台鐵台北站與機捷 A1", link: { kind: "mrt", sys: "TRTC", uid: "BL12", label: "🚇 看北捷台北車站" } },
  "1010": { text: "三鐵共構：可轉乘台北捷運板南線／環狀線與台鐵板橋站", link: { kind: "mrt", sys: "TRTC", uid: "BL07", label: "🚇 看北捷板橋站" } },
  "1020": { text: "連通桃園機場捷運 A18 高鐵桃園站（往機場約 17 分、中壢／桃園市區有快捷公車）", link: { kind: "mrt", sys: "TYMC", uid: "A18", label: "🚇 看機捷 A18 站" } },
  "1030": { text: "連通台鐵六家站（搭六家線約 20 分直達新竹車站）", link: { kind: "rail", mode: "TRA", id: "1194", label: "🚆 看台鐵六家站" } },
  "1035": { text: "連通台鐵豐富站（搭區間車約 6 分直達苗栗車站）", link: { kind: "rail", mode: "TRA", id: "3160", label: "🚆 看台鐵豐富站" } },
  "1040": { text: "三鐵共構：步行 3 分接台鐵新烏日站（往台中車站約 10 分）或台中捷運高鐵台中站", link: { kind: "rail", mode: "TRA", id: "3340", label: "🚆 看台鐵新烏日站" } },
  "1043": { text: "轉乘員林客運快捷公車往田中車站（約 10 分）、員林市區（約 25 分）" },
  "1047": { text: "2 號出口搭 201 快捷公車往斗六車站（約 25 分）或往虎尾市區（約 10 分）" },
  "1050": { text: "2 號出口搭 7211／7212 嘉義 BRT 公車直達嘉義車站（約 25 分）" },
  "1060": { text: "連通台鐵沙崙站（搭沙崙線區間車約 22 分直達台南車站）", link: { kind: "rail", mode: "TRA", id: "4272", label: "🚆 看台鐵沙崙站" } },
  "1070": { text: "三鐵共構：直通高雄捷運紅線左營站（R16）與台鐵新左營站", link: { kind: "rail", mode: "TRA", id: "4340", label: "🚆 看台鐵新左營站" } },
};

const TRA_POPULAR_STATIONS = [
  { id: "1000", name: "台北" },
  { id: "1020", name: "板橋" },
  { id: "1080", name: "桃園" },
  { id: "1210", name: "新竹" },
  { id: "3300", name: "台中" },
  { id: "3360", name: "彰化" },
  { id: "3470", name: "斗六" },
  { id: "4080", name: "嘉義" },
  { id: "4220", name: "台南" },
  { id: "4400", name: "高雄" },
  { id: "7000", name: "花蓮" },
  { id: "6000", name: "台東" },
];

const SEARCH_EXAMPLES = {
  TRTC: "西門、市政府",
  TYMC: "機場、A18",
  TMRT: "市政府、文心",
  KRTC: "左營、美麗島",
  KLRT: "駁二、哈瑪星",
  NTDLRT: "崁頂、漁人碼頭",
  NTALRT: "雙城、十四張",
  THSR: "台北、左營",
  TRA: "斗六、花蓮",
};

let activeSystem = "TRTC";
let activeStationUid = null;
let showAllStations = false; // reset when switching system
let mrtLoadedOnce = false;
let mrtTimer = null;
let searchDebounceTimer = null;
let stationDetailSeq = 0;
let onOpenRouteCb = null;
let onOpenFoodCb = null;

/** Highlight the chosen system, keep its tab on screen, and match the search example to it. */
function syncSystemTabs() {
  const tabsEl = document.getElementById("mrt-system-tabs");
  tabsEl.querySelectorAll(".system-tab").forEach((b) => b.classList.toggle("active", b.dataset.sys === activeSystem));
  const tab = tabsEl.querySelector(".system-tab.active");
  if (tab) tabsEl.scrollLeft = tab.offsetLeft - tabsEl.offsetLeft - (tabsEl.clientWidth - tab.offsetWidth) / 2;
  const eg = SEARCH_EXAMPLES[activeSystem];
  document.getElementById("mrt-search-input").placeholder = eg ? `搜尋車站（如 ${eg}）` : "搜尋車站";
}

export function initMrtModule({ onOpenRoute, onOpenFood }) {
  onOpenRouteCb = onOpenRoute;
  onOpenFoodCb = onOpenFood;

  const tabsEl = document.getElementById("mrt-system-tabs");
  tabsEl.innerHTML = SYSTEMS.map(
    (s) =>
      `<button class="system-tab ${s.id === activeSystem ? "active" : ""}" data-sys="${s.id}" type="button">${s.name}</button>`
  ).join("");

  const searchInput = document.getElementById("mrt-search-input");
  syncSystemTabs();

  tabsEl.querySelectorAll(".system-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (btn.dataset.sys !== activeSystem) {
        searchInput.value = "";
      }
      activeSystem = btn.dataset.sys;
      showAllStations = false;
      showStationListPane();
      loadStationList();
    });
  });

  searchInput.addEventListener("input", () => {
    clearTimeout(searchDebounceTimer);
    searchDebounceTimer = setTimeout(() => loadStationList(), 180);
  });

  document.getElementById("mrt-back-btn").addEventListener("click", showStationListPane);

  window.addEventListener("twtf:open-rail", (e) => {
    const d = e.detail || {};
    if (!isRailSystem(d.mode)) return;
    activeSystem = d.mode;
    if (d.origin) railOdState[d.mode].origin = d.origin;
    if (d.dest) railOdState[d.mode].dest = d.dest;
    if (d.date) railOdState[d.mode].date = d.date;
    searchInput.value = "";
    document.querySelector('.nav-btn[data-tab="mrt"]')?.click();
    showStationListPane();
    loadStationList().then(() => {
      document.getElementById("rail-od-search")?.click();
    });
  });
}

export function ensureMrtLoaded() {
  if (!mrtLoadedOnce) {
    return loadStationList();
  }
  return Promise.resolve();
}

export function resumeMrtAutoRefresh() {
  if (activeStationUid) {
    loadAndRenderStationDetail(true);
    stopMrtAutoRefresh();
    mrtTimer = setInterval(() => {
      if (
        !document.hidden &&
        activeStationUid &&
        document.getElementById("view-mrt")?.classList.contains("active")
      ) {
        loadAndRenderStationDetail(true);
      }
    }, 20000);
  } else {
    ensureMrtLoaded();
  }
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
  syncSystemTabs();
}

export async function loadStationList() {
  const listEl = document.getElementById("mrt-station-list");
  const q = document.getElementById("mrt-search-input").value.trim();
  showTransitAlerts(document.getElementById("mrt-alerts"), [activeSystem]);
  if (isRailSystem(activeSystem)) {
    const res = await loadRailListAndOd(activeSystem, q);
    return res;
  }
  listEl.innerHTML = '<div class="skeleton"></div>';

  try {
    const data = await apiFetch(
      `/api/mrt/stations?system=${encodeURIComponent(activeSystem)}&lat=${state.userLat}&lon=${state.userLon}&q=${encodeURIComponent(q)}`
    );
    mrtLoadedOnce = true;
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
              `<span class="mrt-code-badge" style="background:${safeHexColor(c.color)};color:${c.line === "Y" ? "#16242b" : "#fff"};">${escapeHtml(c.code)}</span>`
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
              <span style="color:var(--text-muted);font-weight:700;font-size:13.5px;">進站＆轉乘 ›</span>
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

/** First / last trains of the day by destination; the last ones left are highlighted. */
export function firstLastHtml(rows, system) {
  if (!rows?.length) {
    return system === "NTDLRT" || system === "NTALRT"
      ? `<div class="meta-line">官方沒有提供這條輕軌的首末班車資料，請以車站公告為準。</div>`
      : "";
  }
  return rows
    .map((r) => {
      const left = r.minutes_left;
      const note = r.gone
        ? `<span class="meta-line" style="margin:0;">今日已收班</span>`
        : left != null && left >= 0 && left <= 60
        ? `<span style="color:var(--warn-text);font-weight:700;font-size:12px;">末班剩 ${left} 分</span>`
        : "";
      return `<div class="mrt-dir-row">
        <span class="mrt-code-badge" style="background:${safeHexColor(r.line_color)};color:${r.line_id === "Y" ? "#16242b" : "#fff"};">${escapeHtml(r.line_id)}</span>
        <div class="mrt-dir-main"><div class="mrt-dir-label">往 ${escapeHtml(r.dest)}</div>${note}</div>
        <span style="white-space:nowrap;font-size:13px;">首 <strong>${escapeHtml(r.first)}</strong>・末 <strong>${escapeHtml(r.last)}</strong></span>
      </div>`;
    })
    .join("");
}

/** Countdown, plus where the train ends when that is not the direction's only terminus. */
function trainEtaHtml(t, dirLabel) {
  const dest = t.dest_name || "";
  const showDest = dest && (!dirLabel.includes(dest) || dirLabel.includes("／"));
  return `<span class="mrt-train">${etaPillHtml(t.eta)}${showDest ? `<span class="mrt-train-dest">到${escapeHtml(dest)}</span>` : ""}</span>`;
}

async function loadAndRenderStationDetail(silent) {
  if (!activeStationUid) return;
  const seq = ++stationDetailSeq;
  const targetSys = activeSystem;
  const targetUid = activeStationUid;
  const pane = document.getElementById("mrt-detail-pane");
  try {
    const data = await apiFetch(
      `/api/mrt/station/${encodeURIComponent(targetSys)}/${encodeURIComponent(targetUid)}`
    );
    if (seq !== stationDetailSeq || activeStationUid !== targetUid || activeSystem !== targetSys) return;
    const st = data.station;
    state.selectedMrt = st;

    const codesHtml = (st.codes || [])
      .map(
        (c) =>
          `<span class="mrt-code-badge" style="background:${safeHexColor(c.color)};color:${c.line === "Y" ? "#16242b" : "#fff"};">${escapeHtml(c.code)}</span>`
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
                    : first && first.stops_away === 0 && first.eta?.seconds != null && first.eta.seconds <= 60
                    ? "列車正在本站進站"
                    : "";
                return `
              <div class="mrt-dir-row">
                <span class="mrt-code-badge" style="background:${safeHexColor(g.line_color)};color:${g.line_id === "Y" ? "#16242b" : "#fff"};">${escapeHtml(g.line_id)}</span>
                <div class="mrt-dir-main">
                  <div class="mrt-dir-label">${escapeHtml(d.label)}</div>
                  ${where ? `<div class="meta-line" style="margin:0;">${where}</div>` : ""}
                </div>
                <div class="mrt-dir-etas">
                  ${d.trains.length ? d.trains.map((t) => trainEtaHtml(t, d.label)).join("") : `<span class="meta-line" style="margin:0;">暫無進站列車</span>`}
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
              <span class="mrt-code-badge" style="background:${safeHexColor(a.line_color)};color:${a.line_id === "Y" ? "#16242b" : "#fff"};">${escapeHtml(a.line_id)}</span>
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

    const firstLast = firstLastHtml(data.first_last, targetSys);
    const busStops = data.nearby_bus_stops || [];
    const poleCardHtml = (pole) => `
          <div class="card" style="margin-top:8px;">
            <div class="stop-card-head">
              <div>
                <div class="stop-title">
                  <span>${escapeHtml(pole.name)}</span>
                  <span class="dir-badge">${escapeHtml(pole.compass?.label || "")}</span>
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
            <a class="btn btn-outline btn-sm" href="${buildWalkNavUrl(st.lat, st.lon, st.name + "捷運站")}" target="_blank" rel="noopener">步行導航</a>
            <button id="btn-mrt-direct-bus" class="btn btn-soft btn-sm" type="button">規劃到此站</button>
            <button id="btn-mrt-food" class="btn btn-primary btn-sm" type="button">站旁美食</button>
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
      ${firstLast ? `<div class="card"><strong>🕒 今天首末班車</strong>${firstLast}</div>` : ""}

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
    if (seq !== stationDetailSeq) return;
    if (!silent) {
      pane.innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    }
  }
}

// ---- THSR (高鐵) & TRA (台鐵) OD Timetable + LiveBoard ----

async function ensureRailCatalog(mode) {
  if (railCatalogCache[mode]) return railCatalogCache[mode];
  const res = await apiFetch(`/api/rail/stations?mode=${encodeURIComponent(mode)}&limit=300`);
  railCatalogCache[mode] = res.stations || [];
  return railCatalogCache[mode];
}

function taipeiTodayStr(offsetDays = 0) {
  const dt = new Date(Date.now() + offsetDays * 86400000);
  return new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Taipei" }).format(dt);
}

async function loadRailListAndOd(mode, q) {
  const listEl = document.getElementById("mrt-station-list");
  listEl.innerHTML = '<div class="skeleton"></div>';
  try {
    const [nearData, catalog] = await Promise.all([
      apiFetch(
        `/api/rail/stations?mode=${encodeURIComponent(mode)}&lat=${state.userLat}&lon=${state.userLon}&q=${encodeURIComponent(q)}`
      ),
      ensureRailCatalog(mode),
    ]);
    mrtLoadedOnce = true;
    const od = railOdState[mode];
    if (!od.date) od.date = taipeiTodayStr(0);

    const isThsr = mode === "THSR";
    const badgeColor = isThsr ? "#ea580c" : "#1d4ed8";
    const modeLabel = isThsr ? "🚄 台灣高鐵" : "🚆 台灣鐵路（台鐵）";
    const optionsHtml = (selectedId) =>
      catalog
        .map(
          (s) =>
            `<option value="${escapeHtml(s.id)}" ${s.id === selectedId ? "selected" : ""}>${escapeHtml(s.name)}${s.city ? `（${escapeHtml(s.city)}）` : ""}</option>`
        )
        .join("");

    const traQuickHtml = !isThsr
      ? `
        <div style="margin-top:8px;">
          <div style="display:flex;gap:6px;align-items:center;margin-bottom:6px;">
            <input id="rail-od-filter" type="search" placeholder="快搜台鐵起訖站名（如 斗六、花蓮、新烏日）" style="flex:1;padding:6px 10px;border-radius:10px;border:1px solid var(--border);background:var(--surface-2);color:var(--text);font-size:13px;" />
          </div>
          <div class="chips-row" style="gap:5px;">
            <span style="font-size:11.5px;color:var(--text-muted);align-self:center;flex-shrink:0;">設終點：</span>
            ${TRA_POPULAR_STATIONS.map(
              (s) => `<button class="chip js-tra-quick-dest" data-id="${s.id}" type="button">${s.name}</button>`
            ).join("")}
          </div>
        </div>
      `
      : "";

    const odCardHtml = `
      <div class="card" style="margin-bottom:12px;">
        <div style="font-weight:800;font-size:15px;margin-bottom:8px;">${modeLabel} 起訖班次查詢${isThsr ? "・含官方票價＆進市區轉乘" : "・含即時誤點"}</div>
        <div style="display:grid;grid-template-columns:minmax(0,1fr) auto minmax(0,1fr);gap:6px;align-items:center;">
          <select id="rail-od-origin" class="select-input" style="min-width:0;width:100%;padding:8px;border-radius:10px;border:1px solid var(--border);background:var(--surface-2);color:var(--text);font-size:14px;">
            ${optionsHtml(od.origin)}
          </select>
          <button id="rail-od-swap" class="btn btn-soft btn-sm" type="button" title="起訖互換">⇄</button>
          <select id="rail-od-dest" class="select-input" style="min-width:0;width:100%;padding:8px;border-radius:10px;border:1px solid var(--border);background:var(--surface-2);color:var(--text);font-size:14px;">
            ${optionsHtml(od.dest)}
          </select>
        </div>
        ${traQuickHtml}
        <div style="display:flex;gap:8px;margin-top:8px;align-items:center;flex-wrap:wrap;">
          <input id="rail-od-date" type="date" value="${escapeHtml(od.date)}" style="padding:7px 10px;border-radius:10px;border:1px solid var(--border);background:var(--surface-2);color:var(--text);font-size:13.5px;" />
          ${
            !isThsr
              ? `<button id="rail-od-express" class="chip ${od.expressOnly ? "active" : ""}" type="button">⚡ 只看對號車</button>`
              : ""
          }
          <button id="rail-od-search" class="btn btn-primary btn-sm" style="flex:1;" type="button">🔍 查詢班次</button>
        </div>
        <div id="rail-od-results" style="margin-top:10px;"></div>
      </div>
    `;

    const stations = nearData.stations || [];
    const NEAR_COUNT = 5;
    const folded = !q && !showAllStations && stations.length > NEAR_COUNT && stations[0]?.distance_m != null;
    const visible = folded ? stations.slice(0, NEAR_COUNT) : stations;

    const stationsHtml = visible.length
      ? `<div class="meta-line" style="margin:2px 0 6px;font-weight:700;">📍 ${q ? "搜尋結果" : "附近車站即時看板"}（點進看發車動態＆站旁美食）</div>` +
        visible
          .map(
            (st) => `
          <div class="card js-open-rail-st" data-mode="${escapeHtml(mode)}" data-id="${escapeHtml(st.id)}" style="margin-bottom:8px;cursor:pointer;">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;">
              <div>
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                  <span class="mrt-code-badge" style="background:${badgeColor};color:#fff;">${isThsr ? "高鐵" : "台鐵"}</span>
                  <strong style="font-size:16px;">${escapeHtml(st.name)}</strong>
                </div>
                ${st.distance_m != null ? `<div class="meta-line">📍 ${st.distance_m >= 1000 ? `${(st.distance_m / 1000).toFixed(1)} 公里` : `${st.distance_m}m`}${st.walk_min <= 25 ? `（走路約 ${st.walk_min} 分）` : ""}</div>` : ""}
              </div>
              <span style="color:var(--text-muted);font-weight:700;font-size:13.5px;">即時看板 ›</span>
            </div>
          </div>
        `
          )
          .join("") +
        (folded
          ? `<button id="btn-mrt-show-all" class="btn btn-soft" style="width:100%;margin-top:4px;" type="button">顯示更多車站（共 ${stations.length} 站）▾</button>`
          : "")
      : `<div class="empty-state">找不到符合條件的${isThsr ? "高鐵" : "台鐵"}車站</div>`;

    listEl.innerHTML = odCardHtml + stationsHtml;

    const originSel = listEl.querySelector("#rail-od-origin");
    const destSel = listEl.querySelector("#rail-od-dest");
    const dateInp = listEl.querySelector("#rail-od-date");

    listEl.querySelector("#rail-od-swap")?.addEventListener("click", () => {
      const tmp = originSel.value;
      originSel.value = destSel.value;
      destSel.value = tmp;
      od.origin = originSel.value;
      od.dest = destSel.value;
    });

    listEl.querySelector("#rail-od-filter")?.addEventListener("input", (e) => {
      const kw = e.target.value.trim().toLowerCase().replace("臺", "台");
      const filtered = kw
        ? catalog.filter((s) => s.name.toLowerCase().replace("臺", "台").includes(kw) || s.id === kw)
        : catalog;
      const fill = (sel, curId) => {
        const list = filtered.length ? filtered : catalog;
        sel.innerHTML = list
          .map((s) => `<option value="${escapeHtml(s.id)}" ${s.id === curId ? "selected" : ""}>${escapeHtml(s.name)}</option>`)
          .join("");
      };
      fill(originSel, originSel.value);
      fill(destSel, destSel.value);
    });

    listEl.querySelectorAll(".js-tra-quick-dest").forEach((btn) => {
      btn.addEventListener("click", () => {
        destSel.value = btn.dataset.id;
        od.dest = btn.dataset.id;
        runOd(false);
      });
    });

    listEl.querySelector("#rail-od-express")?.addEventListener("click", (e) => {
      od.expressOnly = !od.expressOnly;
      e.currentTarget.classList.toggle("active", od.expressOnly);
      if (listEl.querySelector("#rail-od-results")?.innerHTML.trim()) runOd(false);
    });

    const runOd = async (showAll = false) => {
      od.origin = originSel.value;
      od.dest = destSel.value;
      od.date = dateInp.value || taipeiTodayStr(0);
      const outEl = listEl.querySelector("#rail-od-results");
      outEl.innerHTML = '<div class="skeleton"></div>';
      try {
        const res = await apiFetch(
          `/api/rail/timetable?mode=${encodeURIComponent(mode)}&origin=${encodeURIComponent(od.origin)}&dest=${encodeURIComponent(od.dest)}&date=${encodeURIComponent(od.date)}${showAll ? "&all=1" : ""}${!isThsr && od.expressOnly ? "&express=1" : ""}`
        );
        const fares = res.fares || {};
        const fareParts = [];
        if (fares.standard) fareParts.push(`標準車廂 NT$${fares.standard}`);
        if (fares.non_reserved) fareParts.push(`自由座 NT$${fares.non_reserved}`);
        if (fares.tze_chiang) fareParts.push(`自強 NT$${fares.tze_chiang}`);
        if (fares.chu_kuang) fareParts.push(`莒光 NT$${fares.chu_kuang}`);
        if (fares.local) fareParts.push(`區間 NT$${fares.local}`);
        const fareLine = fareParts.length
          ? `<div class="meta-line" style="margin:4px 0;color:var(--brand-dark);font-weight:700;">🎫 成人單程：${fareParts.join("・")}</div>`
          : "";
        const hint = isThsr ? THSR_TRANSFER_HINTS[res.dest?.id] : null;
        const transferHintHtml = hint
          ? `<div class="mrt-exit-hint" style="margin:6px 0;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
              <span>🚉 <strong>${escapeHtml(res.dest.name)}站進市區：</strong>${escapeHtml(hint.text)}</span>
              ${hint.link ? `<button class="btn btn-soft btn-sm js-thsr-xfer-jump" type="button">${escapeHtml(hint.link.label)}</button>` : ""}
            </div>`
          : "";
        const trains = res.trains || [];
        const transfers = res.transfers || [];
        const hasTransfers = !trains.length && transfers.length > 0;
        const noDirectMsg =
          res.total_trains === 0 && !res.total_transfers
            ? `此起訖站無${isThsr ? "高鐵" : "台鐵"}直達或一次轉乘班次`
            : res.total_trains === 0 && res.total_transfers > 0
            ? "今日已無後續轉乘班次，可點下方「顯示今日全部轉乘班次」或切換明天日期"
            : od.expressOnly && res.filtered_total === 0
            ? "此區間今日無對號車直達班次，請取消「⚡ 只看對號車」查看區間車"
            : res.is_today
            ? "今日已無後續班次，可點下方「顯示今日全部班次」或切換明天日期"
            : "該日期查無班次";
        const rowsHtml = trains.length
          ? trains
              .map(
                (t) => `
              <div style="display:flex;justify-content:space-between;align-items:center;padding:8px 0;border-top:1px solid var(--border);gap:8px;${t.departed ? "opacity:0.6;" : ""}">
                <div>
                  <span class="mrt-code-badge" style="background:${badgeColor};color:#fff;">${escapeHtml(t.train_type)}</span>
                  <strong style="margin-left:4px;">${escapeHtml(t.train_no)}</strong>
                  <div class="meta-line" style="margin-top:2px;">
                    <strong style="color:var(--text);font-size:14.5px;">${escapeHtml(t.dep_time)} → ${escapeHtml(t.arr_time)}</strong>
                    ${t.duration_min != null ? `・車程 ${t.duration_min} 分` : ""}
                  </div>
                </div>
                <div style="display:flex;align-items:center;gap:6px;flex-shrink:0;">
                  <span class="eta-pill ${t.departed ? "unknown" : t.delay_min > 0 ? "arriving" : "eta"}">${escapeHtml(t.status_label)}</span>
                  <button class="btn btn-soft btn-sm js-rail-share" data-share="${escapeHtml(`${isThsr ? "🚄 高鐵" : "🚆 台鐵"} ${t.train_type} #${t.train_no}｜${res.date} ${res.origin.name} ${t.dep_time} → ${res.dest.name} ${t.arr_time}（${t.duration_min ?? "?"}分${fares.standard ? `・標準 NT$${fares.standard}` : fares.tze_chiang ? `・自強 NT$${fares.tze_chiang}` : ""}）`)}" type="button" title="複製班次給旅伴">📋</button>
                </div>
              </div>
            `
              )
              .join("")
          : hasTransfers
          ? `<div class="mrt-exit-hint" style="margin:6px 0;">🔄 此區間無直達車，已為您規劃 <strong>台鐵轉乘一次</strong> 方案：</div>` +
            transfers
              .map((xf) => {
                const l1 = xf.leg1 || {};
                const l2 = xf.leg2 || {};
                const ts = xf.transfer_station || {};
                const shareTxt = `🚆 台鐵轉乘一次｜${res.date} ${res.origin.name} ${xf.dep_time} → ${res.dest.name} ${xf.arr_time}（共 ${xf.total_min} 分）\n① ${l1.train_type} #${l1.train_no}（${l1.dep_time}→${l1.arr_time} 至 ${ts.name}）\n🔄 於 ${ts.name} 轉乘（等 ${xf.wait_min} 分）\n② ${l2.train_type} #${l2.train_no}（${l2.dep_time}→${l2.arr_time}）`;
                return `
              <div style="padding:9px 0;border-top:1px solid var(--border);${xf.departed ? "opacity:0.6;" : ""}">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                  <div>
                    <strong style="color:var(--text);font-size:14.5px;">${escapeHtml(xf.dep_time)} → ${escapeHtml(xf.arr_time)}</strong>
                    <span class="meta-line">・共 ${xf.total_min} 分（${escapeHtml(ts.name)}轉乘 ${xf.wait_min} 分）</span>
                  </div>
                  <div style="display:flex;align-items:center;gap:6px;flex-shrink:0;">
                    <span class="eta-pill ${xf.departed ? "unknown" : "eta"}">${xf.departed ? "已開" : "轉乘 1 次"}</span>
                    <button class="btn btn-soft btn-sm js-rail-share" data-share="${escapeHtml(shareTxt)}" type="button" title="複製轉乘行程給旅伴">📋</button>
                  </div>
                </div>
                <div class="meta-line" style="margin-top:4px;line-height:1.5;">
                  ① <span class="mrt-code-badge" style="background:${badgeColor};color:#fff;">${escapeHtml(l1.train_type)}</span> <strong>#${escapeHtml(l1.train_no)}</strong> ${escapeHtml(res.origin.name)} ${escapeHtml(l1.dep_time)} → ${escapeHtml(ts.name)} ${escapeHtml(l1.arr_time)}<br>
                  ② <span class="mrt-code-badge" style="background:${badgeColor};color:#fff;">${escapeHtml(l2.train_type)}</span> <strong>#${escapeHtml(l2.train_no)}</strong> ${escapeHtml(ts.name)} ${escapeHtml(l2.dep_time)} → ${escapeHtml(res.dest.name)} ${escapeHtml(l2.arr_time)}
                </div>
              </div>
            `;
              })
              .join("")
          : `<div class="empty-state" style="padding:12px;">${noDirectMsg}</div>`;

        const availCount = res.filtered_total ?? res.total_trains ?? 0;
        const showAllDirect = res.is_today && !showAll && availCount > trains.length;
        const showAllXfer = res.is_today && !showAll && res.total_trains === 0 && (res.total_transfers || 0) > transfers.length;
        outEl.innerHTML = `
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:4px;">
            <strong style="font-size:14px;">${escapeHtml(res.origin.name)} → ${escapeHtml(res.dest.name)}（${escapeHtml(res.date)}）</strong>
            <button class="btn btn-soft btn-sm js-rail-dest-food" type="button">🍜 ${escapeHtml(res.dest.name)}站旁美食</button>
          </div>
          ${fareLine}
          ${transferHintHtml}
          ${rowsHtml}
          ${
            showAllDirect
              ? `<button class="btn btn-outline btn-sm js-rail-show-all" style="width:100%;margin-top:8px;" type="button">顯示今日全部 ${availCount} 班次</button>`
              : showAllXfer
              ? `<button class="btn btn-outline btn-sm js-rail-show-all" style="width:100%;margin-top:8px;" type="button">顯示今日全部 ${res.total_transfers} 組轉乘班次</button>`
              : ""
          }
        `;
        outEl.querySelector(".js-rail-dest-food")?.addEventListener("click", () => {
          if (onOpenFoodCb && res.dest) {
            onOpenFoodCb({ label: `${isThsr ? "🚄 高鐵" : "🚆 台鐵"}${res.dest.name}站周邊`, lat: res.dest.lat, lon: res.dest.lon });
          }
        });
        outEl.querySelector(".js-thsr-xfer-jump")?.addEventListener("click", () => {
          if (!hint?.link) return;
          if (hint.link.kind === "mrt") {
            openMrtStation(hint.link.sys, hint.link.uid);
          } else if (hint.link.kind === "rail") {
            openRailStationDetail(hint.link.mode, hint.link.id);
          }
        });
        outEl.querySelectorAll(".js-rail-share").forEach((b) => {
          b.addEventListener("click", async () => {
            const text = b.dataset.share || "";
            try {
              await navigator.clipboard.writeText(text);
              showToast("📋 已複製班次資訊，可直接貼給旅伴！");
            } catch {
              showToast(text, 6000);
            }
          });
        });
        outEl.querySelector(".js-rail-show-all")?.addEventListener("click", () => runOd(true));
      } catch (err) {
        outEl.innerHTML = `<div class="empty-state" style="padding:12px;">${escapeHtml(err.message)}</div>`;
      }
    };

    listEl.querySelector("#rail-od-search")?.addEventListener("click", () => runOd(false));

    listEl.querySelectorAll(".js-open-rail-st").forEach((card) => {
      card.addEventListener("click", () => openRailStationDetail(card.dataset.mode, card.dataset.id));
    });
    listEl.querySelector("#btn-mrt-show-all")?.addEventListener("click", () => {
      showAllStations = true;
      loadStationList();
    });
  } catch (err) {
    listEl.innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
  }
}

async function openRailStationDetail(mode, stationId) {
  stopMrtAutoRefresh();
  // Forget the MRT station, or switching tabs and back would resume it over this board
  activeStationUid = null;
  document.getElementById("mrt-list-pane").style.display = "none";
  document.getElementById("mrt-detail-pane").style.display = "flex";
  document.getElementById("mrt-back-btn").style.display = "inline-flex";
  document.getElementById("mrt-system-tabs").style.display = "none";

  const pane = document.getElementById("mrt-detail-pane");
  pane.innerHTML = '<div class="skeleton"></div>';
  const isThsr = mode === "THSR";
  const badgeColor = isThsr ? "#ea580c" : "#1d4ed8";

  try {
    const data = await apiFetch(`/api/rail/liveboard/${encodeURIComponent(mode)}/${encodeURIComponent(stationId)}`);
    const st = data.station;
    const trains = data.trains || [];
    const trainsHtml = trains.length
      ? trains
          .map(
            (t) => `
          <div class="arrival-row">
            <div>
              <span class="mrt-code-badge" style="background:${badgeColor};color:#fff;">${escapeHtml(t.train_type)}</span>
              <strong style="margin-left:5px;">${escapeHtml(t.train_no)}</strong>
              <span class="meta-line" style="margin-left:6px;">${escapeHtml(t.direction_label)} 往 ${escapeHtml(t.ending_station)}</span>
            </div>
            <div style="text-align:right;">
              <strong>${escapeHtml(t.departure_time)}</strong>
              <span class="eta-pill ${t.is_delayed ? "arriving" : "eta"}" style="margin-left:6px;">${escapeHtml(t.status_label)}</span>
            </div>
          </div>
        `
          )
          .join("")
      : `<div class="empty-state">${escapeHtml(data.error || "目前無即將發車的列車資料")}</div>`;

    pane.innerHTML = `
      <div class="card card-guide">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <span class="mrt-code-badge" style="background:${badgeColor};color:#fff;">${isThsr ? "高鐵" : "台鐵"}</span>
          <h2 style="margin:0;font-size:20px;">${escapeHtml(st.name)}站</h2>
          <span class="meta-line" style="margin:0;">${escapeHtml(data.now_time || "")} 更新</span>
        </div>
        ${st.address ? `<div class="meta-line" style="margin-top:4px;">📍 ${escapeHtml(st.address)}</div>` : ""}
        <div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap;">
          <a class="btn btn-primary btn-sm" href="${buildWalkNavUrl(st.lat, st.lon, st.name + "車站")}" target="_blank" rel="noopener">🧭 導航去車站</a>
          <button id="btn-rail-food" class="btn btn-soft btn-sm" type="button">🍜 站旁美食</button>
          <button id="btn-rail-refresh" class="btn btn-outline btn-sm" type="button">↻ 立即更新</button>
        </div>
      </div>

      <div class="card">
        <div style="font-weight:800;margin-bottom:8px;">${isThsr ? "🚄 即將發車班次" : "🚆 即時發車與誤點看板"}</div>
        ${trainsHtml}
      </div>
    `;

    pane.querySelector("#btn-rail-refresh")?.addEventListener("click", () => {
      openRailStationDetail(mode, stationId);
      showToast("已更新最新班次與誤點動態");
    });
    pane.querySelector("#btn-rail-food")?.addEventListener("click", () => {
      if (onOpenFoodCb) {
        onOpenFoodCb({ label: `${isThsr ? "🚄 高鐵" : "🚆 台鐵"}${st.name}站周邊`, lat: st.lat, lon: st.lon });
      }
    });
  } catch (err) {
    pane.innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
  }
}
