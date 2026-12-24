/** Multi-modal & direct bus plan card renderers + zero-cost map trajectory preview builder */

import {
  buildWalkNavUrl,
  crowdBadgeHtml,
  escapeHtml,
  etaPillHtml,
  routesWithClosedFold,
  safeHexColor,
  showToast,
  state,
} from "./api.js";
import { openAlightModal, openBoardingModal } from "./alerts.js";
import { iconSvg } from "./icons.js";
import { locationIsDefault, locationStatusText, pickLocationButtonHtml } from "./location.js";
import { THSR_TRANSFER_HINTS } from "./mrt.js";
import { legEta, metroLegTitle, metroStationLabel, sideCheckHtml, viaStopsHtml } from "./plan-format.js";
import { planSystems, showTransitAlerts } from "./transit-alerts.js";

const ROUTES_PREVIEW_COUNT = 8;

/** Format compact ETA text for header multi-bus chips */
export function compactEtaText(eta) {
  if (!eta) return "--";
  if (eta.status === "arriving") return "進站中";
  if (eta.status === "scheduled") return eta.label;
  if (eta.seconds !== null && eta.seconds !== undefined) {
    const mins = Math.max(1, Math.round(eta.seconds / 60));
    return `${mins}分`;
  }
  return eta.text || "待發";
}

/** Build zero-API-cost polyline segments & waypoints from a plan object for Leaflet preview */
export function buildPlanPreviewPayload(plan, fromPt, toPt) {
  const segments = [];
  const waypoints = [];
  let cursor =
    fromPt && Number.isFinite(fromPt.lat) && Number.isFinite(fromPt.lon)
      ? [fromPt.lat, fromPt.lon]
      : null;

  if (cursor) {
    waypoints.push({
      lat: cursor[0],
      lon: cursor[1],
      role: "origin",
      badge: "起",
      label: fromPt.name || "起點",
    });
  }

  for (const leg of plan?.legs || []) {
    if (leg.type === "bus_pole") {
      const pole = leg.pole || {};
      const r0 = (leg.routes || [])[0] || {};
      if (Number.isFinite(pole.lat) && Number.isFinite(pole.lon)) {
        const boardPt = [pole.lat, pole.lon];
        if (cursor && (cursor[0] !== boardPt[0] || cursor[1] !== boardPt[1])) {
          segments.push({ kind: "walk", points: [cursor, boardPt] });
        }
        waypoints.push({
          lat: pole.lat,
          lon: pole.lon,
          role: "transit",
          color: "#1d4ed8",
          badge: r0.route_name || "公車",
          label: `${pole.name}（搭 ${r0.route_name || "公車"}）`,
        });
        cursor = boardPt;
      }
      if (Number.isFinite(r0.dest_lat) && Number.isFinite(r0.dest_lon)) {
        const alightPt = [r0.dest_lat, r0.dest_lon];
        if (cursor) {
          segments.push({ kind: "bus", color: "#1d4ed8", points: [cursor, alightPt] });
        }
        waypoints.push({
          lat: r0.dest_lat,
          lon: r0.dest_lon,
          role: "transit",
          color: "#334155",
          badge: "下",
          label: r0.dest_stop_name || "下車站牌",
        });
        cursor = alightPt;
      }
    } else if (leg.type === "mrt") {
      const fSt = leg.from_station || {};
      const tSt = leg.to_station || {};
      const segColor = leg.segments?.[0]?.color || "#059669";
      const segBadge = leg.segments?.[0]?.badge || leg.segments?.[0]?.line || "捷運";
      if (Number.isFinite(fSt.lat) && Number.isFinite(fSt.lon)) {
        const boardPt = [fSt.lat, fSt.lon];
        if (cursor && (cursor[0] !== boardPt[0] || cursor[1] !== boardPt[1])) {
          segments.push({ kind: "walk", points: [cursor, boardPt] });
        }
        waypoints.push({
          lat: fSt.lat,
          lon: fSt.lon,
          role: "transit",
          color: segColor,
          badge: segBadge,
          label: metroStationLabel(fSt),
        });
        cursor = boardPt;
      }
      if (Number.isFinite(tSt.lat) && Number.isFinite(tSt.lon)) {
        const alightPt = [tSt.lat, tSt.lon];
        if (cursor) {
          segments.push({ kind: "mrt", color: segColor, points: [cursor, alightPt] });
        }
        waypoints.push({
          lat: tSt.lat,
          lon: tSt.lon,
          role: "transit",
          color: segColor,
          badge: "出站",
          label: metroStationLabel(tSt),
        });
        cursor = alightPt;
      }
    }
  }

  if (toPt && Number.isFinite(toPt.lat) && Number.isFinite(toPt.lon)) {
    const endPt = [toPt.lat, toPt.lon];
    if (cursor && (cursor[0] !== endPt[0] || cursor[1] !== endPt[1])) {
      const hasRide = segments.some((s) => s.kind !== "walk");
      segments.push({
        kind: hasRide ? "walk" : "rail",
        color: "#1d4ed8",
        points: [cursor, endPt],
      });
    }
    waypoints.push({
      lat: endPt[0],
      lon: endPt[1],
      role: "dest",
      badge: "終",
      label: toPt.name || "終點",
    });
  }

  return {
    title: `${plan?.kind_label || "推薦方案"}（約 ${plan?.total_min ?? "--"} 分）`,
    subtitle: plan?.summary_text || "實線為乘車段・虛線為步行轉乘段",
    segments,
    waypoints,
  };
}

const isTransferLeg = (plan, leg) =>
  (plan.legs || []).find((l) => l.type === "bus_pole" || l.type === "mrt") !== leg;

function sameStopEtaChipsHtml(plan) {
  const busLegs = (plan.legs || []).filter((l) => l.type === "bus_pole" && (l.routes || []).length > 0);
  if (!busLegs.length) return "";
  return busLegs
    .map((leg, bIdx) => {
      const routes = leg.routes || [];
      const poleName = leg.pole?.name || "站牌";
      const prefix = busLegs.length > 1 ? (bIdx === 0 ? `① ${poleName}` : `② 轉乘 ${poleName}`) : `${poleName}`;
      const chips = routes
        .slice(0, 6)
        .map((r) => {
          const st = legEta(r, leg, isTransferLeg(plan, leg))?.status || "";
          const cls = st === "arriving" ? "is-arriving" : st === "soon" ? "is-soon" : "";
          return `<span class="mini-bus-eta ${cls}"><strong>${escapeHtml(r.route_name)}</strong> ${escapeHtml(compactEtaText(legEta(r, leg, isTransferLeg(plan, leg))))}</span>`;
        })
        .join("");
      const more = routes.length > 6 ? `<span class="mini-bus-more">+${routes.length - 6} 路</span>` : "";
      return `<div class="plan-multi-eta-row"><span class="plan-multi-eta-label">${escapeHtml(prefix)}</span>${chips}${more}</div>`;
    })
    .join("");
}

function transferPoints(plan) {
  const rides = (plan.legs || []).filter((leg) => leg.type === "bus_pole" || leg.type === "mrt");
  return rides
    .slice(1)
    .map((leg) => {
      const p = leg.type === "mrt" ? leg.from_station || {} : leg.pole || {};
      return { name: leg.type === "mrt" ? metroStationLabel(p) : p.name, lat: p.lat, lon: p.lon };
    })
    .filter((p) => p.name && p.lat != null && p.lon != null);
}

function lineBadgeHtml(s) {
  const dark = s.line === "Y";
  return `<span class="mrt-code-badge" style="background:${safeHexColor(s.color)};color:${dark ? "#16242b" : "#fff"};">${escapeHtml(s.badge || s.line)}</span>`;
}

function transferFoodHtml(plan, directTo) {
  const points = transferPoints(plan);
  const items = [...points];
  if (directTo && Number.isFinite(directTo.lat) && Number.isFinite(directTo.lon)) {
    items.push({ name: directTo.name, lat: directTo.lat, lon: directTo.lon, isDest: true });
  }
  if (!items.length) return "";
  const buttons = items
    .map(
      (p) =>
        `<button class="btn btn-soft btn-sm js-xfer-food" data-name="${escapeHtml(p.name)}" data-lat="${p.lat}" data-lon="${p.lon}" type="button">${iconSvg("utensils", 13)} ${escapeHtml(p.name)}${p.isDest ? "周邊美食" : "順便吃"}</button>`
    )
    .join("");
  return `<div class="plan-xfer-food"><span>美食探索：</span>${buttons}</div>`;
}

function planStripHtml(plan) {
  const parts = (plan.legs || [])
    .map((leg) => {
      if (leg.type === "walk") {
        return leg.minutes ? `<span class="strip-walk">步行 ${leg.minutes}分</span>` : "";
      }
      if (leg.type === "station_access") {
        const accLabel = leg.by === "taxi" ? "計程車" : leg.shuttle ? "台鐵接駁" : "接駁";
        return `<span class="strip-bus">${accLabel} ${leg.minutes}分</span>`;
      }
      if (leg.type === "intercity_rail") {
        const badge = leg.mode === "THSR"
          ? '<span class="mrt-code-badge" style="background:#ea580c;color:#fff;">高鐵</span>'
          : '<span class="mrt-code-badge" style="background:#1d4ed8;color:#fff;">台鐵</span>';
        const train = leg.estimated ? "" : ` ${escapeHtml(leg.dep_time || "")}`;
        return `<span class="strip-mrt-wrap">${badge}<span class="strip-mrt">${escapeHtml(leg.origin_name)}→${escapeHtml(leg.dest_name)}${train}</span></span>`;
      }
      if (leg.type === "bus_pole") {
        const rlist = leg.routes || [];
        const names = rlist.slice(0, 3).map((r) => r.route_name).join("／") || leg.best_route_name || "公車";
        const suffix = rlist.length > 3 ? ` 等${rlist.length}路` : "";
        return `<span class="strip-bus">${leg.coach ? "客運" : "公車"} ${escapeHtml(names + suffix)}</span>`;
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

export function renderMultiModalPlans(data, ctx) {
  const {
    directFrom,
    directTo,
    expandedPlanIds,
    expandedRouteLists,
    ensureFirstExpanded,
    onRefresh,
    onOpenRoute,
    onLockMap,
    onOpenFood,
  } = ctx;

  const resultsEl = document.getElementById("direct-results");
  const plans = data.plans || [];
  const fromLabel = directFrom ? directFrom.name : "目前位置";
  const fromCoord = directFrom
    ? { name: directFrom.name, lat: directFrom.lat, lon: directFrom.lon }
    : { name: "目前位置", lat: state.userLat, lon: state.userLon };

  if (!plans.length) {
    resultsEl.innerHTML = `
      <div class="card empty-state">
        從「${escapeHtml(fromLabel)}」附近找不到可抵達「${escapeHtml(directTo?.name || "終點")}」的大眾運輸路線。<br/>
        ${escapeHtml(data.service_notice || "可嘗試直接導航前往或確認起終點位置。")}
      </div>
    `;
    return;
  }

  ensureFirstExpanded(plans[0].id);
  const bestId = ctx.bestPlanId || plans[0].id;

  // Without a direct bus, the alert can only cover a plan's first ride when that ride is a bus
  const firstRide = (p) => (p.legs || []).find((l) => l.type !== "walk" && l.type !== "station_access");
  const firstBusLeg = plans.map(firstRide).find((l) => l?.type === "bus_pole" && l.routes?.[0]?.dest_lat != null);

  const hasDirectBus = plans.some((p) => p.kind === "bus_direct");
  const defaultOriginWarning =
    !directFrom && locationIsDefault()
      ? `<div class="loc-status is-warn">${escapeHtml(locationStatusText())}。起點不是你的實際位置。 ${pickLocationButtonHtml()}</div>`
      : "";
  const tMode = data.time_mode || "now";
  const timeModeBanner =
    tMode !== "now" && data.target_label
      ? `<div class="mrt-exit-hint" style="margin-bottom:8px;">${tMode === "arrive" ? `設定 <strong>${escapeHtml(data.target_label)} 前抵達</strong>（已反推建議出發時間）` : `設定 <strong>${escapeHtml(data.target_label)} 出發</strong>`}・公車與捷運依班表或一般班距估算</div>`
      : "";
  const cityNotes = (data.city?.notices || []).filter(Boolean);
  const cityBanner = cityNotes.length
    ? `<div class="mrt-exit-hint" style="margin-bottom:8px;">${cityNotes.map((n) => escapeHtml(n)).join("<br/>")}</div>`
    : "";
  const serviceBanner = data.service_notice
    ? `<div class="loc-status is-warn" style="margin-bottom:8px;">${escapeHtml(data.service_notice)}</div>`
    : "";
  const isNow = tMode === "now";
  const summaryBanner = `<div id="plan-transit-alerts"></div>${defaultOriginWarning}${timeModeBanner}${serviceBanner}${cityBanner}
    <div class="plan-results-bar">
      <span><strong>${plans.length}</strong> 套多元方案・${escapeHtml(data.now_time || "")} 更新</span>
      <div class="plan-results-actions">
        ${isNow && directTo && !data.city && (hasDirectBus || firstBusLeg) ? `<button id="btn-board-alert-plan" class="btn btn-primary btn-sm" type="button">${iconSvg("bell", 13)} ${hasDirectBus ? "有車提醒" : "首段提醒"}</button>` : ""}
        ${directTo ? `<button id="btn-dest-food-plan" class="btn btn-soft btn-sm" type="button">${iconSvg("utensils", 13)} 終點美食</button>` : ""}
        ${directTo ? `<a class="btn btn-outline btn-sm" href="${buildWalkNavUrl(directTo.lat, directTo.lon, directTo.name)}" target="_blank" rel="noopener">導航終點</a>` : ""}
        <button id="btn-refresh-direct" class="btn btn-soft btn-sm" type="button">↻ 更新</button>
      </div>
    </div>
    ${plans[0].id !== bestId ? `<div class="meta-line" style="margin-bottom:8px;">有更推薦的方案了，按「↻ 更新」重新排序。</div>` : ""}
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
                <span>${iconSvg("walk", 14)} ${escapeHtml(leg.text)}</span>
                <strong>${leg.distance_m}m・約 ${leg.minutes} 分</strong>
              </div>
            `;
          }
          if (leg.type === "station_access") {
            const hint =
              leg.direction === "from_station" && leg.by !== "taxi" && plan.legs?.some((l) => l.type === "intercity_rail" && l.mode === "THSR")
                ? THSR_TRANSFER_HINTS[leg.station_id]
                : null;
            const accTag = leg.by === "taxi" ? "🚕 計程車" : leg.shuttle ? "台鐵接駁" : "市區接駁";
            return `
              <div class="plan-leg-walk">
                <span><strong>${accTag}</strong>・${escapeHtml(leg.text)}</span>
                <strong>約 ${leg.minutes} 分</strong>
              </div>
              ${hint ? `<div class="mrt-exit-hint"><strong>${escapeHtml(leg.station_name)}站進市區：</strong>${escapeHtml(hint.text)}</div>` : ""}
            `;
          }
          if (leg.type === "intercity_rail") {
            const isThsr = leg.mode === "THSR";
            const badgeColor = isThsr ? "#ea580c" : "#1d4ed8";
            const modeTag = `<span class="mrt-code-badge" style="background:${badgeColor};color:#fff;">${isThsr ? "高鐵" : "台鐵"}</span>`;
            const x = leg.transfer;
            const title = leg.estimated
              ? `${modeTag} ${escapeHtml(leg.origin_name)}站 → ${escapeHtml(leg.dest_name)}站（車程約 ${leg.est_ride_min} 分・估算）`
              : `${modeTag} ${escapeHtml(leg.train_type || "")} ${escapeHtml(leg.train_no || "")} 次${leg.next_day ? "（明天）" : ""}`;
            const timeLine = leg.estimated
              ? `<div class="meta-line" style="margin-top:4px;">暫時取不到時刻表，時間為估算；請按右方按鈕查實際班次</div>`
              : `<div style="margin-top:4px;"><strong style="font-size:14.5px;">${escapeHtml(leg.dep_time)} ${escapeHtml(leg.origin_name)}站 → ${escapeHtml(leg.arr_time)} ${escapeHtml(leg.dest_name)}站</strong>・車程 ${leg.ride_min} 分</div>
                 ${x ? `<div class="meta-line" style="margin-top:2px;">轉乘：${escapeHtml(x.leg1.arr_time)} 於<strong>${escapeHtml(x.station.name)}站</strong>下車，等 ${x.wait_min} 分轉 ${escapeHtml(x.leg2.train_type)} ${escapeHtml(x.leg2.train_no)} 次（${escapeHtml(x.leg2.dep_time)} 開）</div>` : ""}`;
            return `
              <div class="plan-leg-mrt" style="border-left-color:${badgeColor};">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
                  <strong style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap;">${title}</strong>
                  <button class="btn btn-primary btn-sm js-open-intercity-rail" data-mode="${escapeHtml(leg.mode)}" data-orig="${escapeHtml(leg.origin_id)}" data-dest="${escapeHtml(leg.dest_id)}" data-date="${escapeHtml(leg.target_date || data.target_date || "")}" type="button">${isThsr ? "查高鐵班次與票價" : "查台鐵班次與票價"}</button>
                </div>
                ${timeLine}
              </div>
            `;
          }
          if (leg.type === "mrt") {
            const fromSt = leg.from_station || {};
            const toSt = leg.to_station || {};
            const accent = safeHexColor(leg.segments?.[0]?.color, "#1d4ed8");
            const segsHtml = (leg.segments || [])
              .map(
                (s) => `
              <div class="mrt-seg-row">
                ${lineBadgeHtml(s)}
                <span><strong>${escapeHtml(s.from_name)}</strong> → <strong>${escapeHtml(s.to_name)}</strong></span>
                <span class="meta-line" style="margin:0;">（${s.stops} 站・約 ${s.est_min} 分・往 ${escapeHtml(s.headsign)}${s.express ? "・直達車" : ""}${s.last_train ? `・末班 ${escapeHtml(s.last_train)}` : ""}）</span>
              </div>
            `
              )
              .join("");
            const exitHintHtml = leg.exit_hint
              ? `<div class="mrt-exit-hint" style="margin-top:6px;"><strong>${escapeHtml(toSt.name || "")}出站指引：</strong>${escapeHtml(leg.exit_hint)}</div>`
              : "";
            return `
              <div class="plan-leg-mrt" style="border-left-color:${accent};">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
                  <strong>${metroLegTitle(leg)}（${escapeHtml(leg.wait_text || "")}・車程約 ${leg.ride_min} 分）</strong>
                  <div style="display:flex;gap:6px;">
                    <a class="btn btn-outline btn-sm" href="${buildWalkNavUrl(fromSt.lat, fromSt.lon, metroStationLabel(fromSt))}" target="_blank" rel="noopener">進站導航</a>
                    <button class="btn btn-soft btn-sm js-plan-open-mrt" data-sys="${escapeHtml(fromSt.system || "TRTC")}" data-uid="${escapeHtml(fromSt.uid || "")}" type="button">看進站倒數</button>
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
            polesToLock.push({ pole, routes, side_check: leg.side_check, hasTransfer: Boolean(plan.transfers) });
            const listKey = `${plan.id}|${pole.pole_id || pIdx}`;
            const prevLeg = plan.legs[legIdx - 1];
            const reachSec = legIdx === 1 && prevLeg?.type === "walk" ? (prevLeg.minutes || 0) * 60 : 0;
            const extraCount = Math.max(0, routes.length - ROUTES_PREVIEW_COUNT);
            const isTransfer = isTransferLeg(plan, leg);
            const isMissed = (r) => reachSec > 60 && r.eta?.seconds != null && r.eta.seconds >= 0 && r.eta.seconds < reachSec - 20;
            const outlierNote = (r) => {
              if (legIdx !== 1 || r.route_name !== leg.best_route_name || r.eta?.seconds == null || r.eta.status === "timetable" || leg.wait_min == null) return "";
              const liveMin = Math.round(r.eta.seconds / 60);
              const planMin = Math.round(reachSec / 60) + leg.wait_min;
              if (liveMin - planMin < 10) return "";
              return `<div class="meta-line eta-outlier-note">即時 ${liveMin} 分（疑似異常，依班距估約 ${planMin} 分）</div>`;
            };
            const routesHtml = routes
              .map((r, rIdx) => {
                const aIdx = routesForAlight.length;
                routesForAlight.push(r);
                const shownEta = legEta(r, leg, isTransfer);
                const liveBus = !isTransfer || shownEta?.catchable;
                return `
              <div class="route-row ${r.nationwide ? "" : "js-direct-open-route"} ${rIdx >= ROUTES_PREVIEW_COUNT ? "route-extra" : ""} ${isMissed(r) ? "is-missed" : ""}" data-route="${escapeHtml(r.route_key)}" data-gb="${escapeHtml(r.go_back || r.dest_go_back)}" data-stop="${escapeHtml(r.stop_key || "")}">
                <div style="display:flex;align-items:flex-start;gap:10px;min-width:0;flex:1;">
                  ${etaPillHtml(shownEta)}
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
                    ${(r.next_stop && rIdx > 0) || r.next_times?.length ? `<div class="meta-line" style="margin-top:2px;">${[r.next_stop && rIdx > 0 ? `上車後下一站：<strong>${escapeHtml(r.next_stop)}</strong>` : "", r.next_times?.length ? `再下一班 ${escapeHtml(r.next_times[0])}` : ""].filter(Boolean).join("・")}</div>` : ""}
                    ${outlierNote(r)}
                    ${viaStopsHtml(r)}
                    ${liveBus && r.approaching_bus ? `<div>${crowdBadgeHtml(r.approaching_bus)}</div>` : ""}
                  </div>
                </div>
                ${
                  r.nationwide
                    ? ""
                    : `<div style="display:flex;flex-direction:column;align-items:flex-end;gap:5px;flex-shrink:0;">
                  <button class="btn btn-outline btn-sm js-route-alight" data-aidx="${aIdx}" type="button">下車提醒</button>
                  <span style="color:var(--text-muted);font-weight:700;font-size:12px;">站序 ›</span>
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
                      <span>${iconSvg("bus", 15)} ${escapeHtml(pole.name)}</span>
                      <span class="dir-badge">${escapeHtml(pole.compass?.label || "")}</span>
                    </div>
                    <div class="meta-line">${escapeHtml(pole.address || "")}</div>
                    <div style="font-size:12px;font-weight:700;color:var(--ok-text);margin-top:2px;">${escapeHtml(pole.summary || "")}</div>
                  </div>
                </div>
                ${leg.side_check ? sideCheckHtml(leg.side_check.next, leg.side_check.wrong_next, leg.routes?.[0]?.route_name) : ""}
                <div style="display:flex;gap:6px;margin:8px 0;flex-wrap:wrap;">
                  <a class="btn btn-primary btn-sm" href="${buildWalkNavUrl(pole.lat, pole.lon, pole.name)}" target="_blank" rel="noopener">導航去站牌</a>
                  <button class="btn btn-outline btn-sm js-plan-lock-pole" data-pidx="${pIdx}" type="button">地圖鎖定站牌</button>
                  ${isNow && routes[0]?.dest_lat != null && routes[0]?.dest_lon != null ? `<button class="btn btn-soft btn-sm js-plan-board-pole" data-pidx="${pIdx}" type="button">到站提醒</button>` : ""}
                </div>
                <div class="same-pole-banner">${!isNow ? "同站牌可搭路線・依班表或班距估算" : isTransfer ? "轉乘站可搭路線・到站後的等車時間" : "同站牌可搭路線到站時間一覽"}（共 ${routes.length} 路）</div>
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
        <div class="plan-card ${plan.id === bestId ? "is-best" : ""} ${isOpen ? "is-open" : ""}" data-plan-id="${escapeHtml(plan.id)}">
          <div class="plan-card-head js-plan-toggle" role="button" tabindex="0" aria-expanded="${isOpen}">
            <div class="plan-head-main">
              <div class="plan-head-title">
                <strong>方案 ${idx + 1}</strong>
                ${badgesHtml}
              </div>
              ${planStripHtml(plan)}
              ${sameStopEtaChipsHtml(plan)}
              <div class="meta-line">步行 ${plan.total_walk_m}m・${transferText}</div>
              ${plan.service_note ? `<div class="meta-line" style="color:var(--warn-text);font-weight:700;">⚠️ ${escapeHtml(plan.service_note)}</div>` : ""}
            </div>
            <div class="plan-eta-box">
              <div class="plan-total-min">約 ${plan.total_min} 分</div>
              ${
                tMode === "arrive"
                  ? `<div class="plan-arrive-at" style="${plan.is_past_departure ? "color:var(--danger-text);font-weight:700;" : "font-weight:700;"}">${plan.is_past_departure ? "建議時刻已過" : `建議 ${escapeHtml(plan.departure_time || "")} 出發`}</div><div class="meta-line" style="margin:0;font-size:11px;">${escapeHtml(plan.arrival_time || "")} 抵達</div>`
                  : tMode === "depart"
                  ? `<div class="plan-arrive-at">${escapeHtml(plan.departure_time || "")} → ${escapeHtml(plan.arrival_time || "")}${plan.crosses_midnight ? " (隔日)" : ""}</div>`
                  : plan.next_day
                  ? `<div class="plan-arrive-at" style="font-weight:700;">明天 ${escapeHtml(plan.departure_time || "")} 出發</div><div class="meta-line" style="margin:0;font-size:11px;">${escapeHtml(plan.arrival_time || "")} 抵達</div>`
                  : `<div class="plan-arrive-at">${escapeHtml(plan.arrival_time || "")}${plan.crosses_midnight ? " (隔日)" : ""} 抵達</div>`
              }
              <div class="plan-chevron" aria-hidden="true">▾</div>
            </div>
          </div>
          <div class="plan-legs">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
              <div class="plan-summary-line" style="margin:0;">${escapeHtml(plan.kind_label)}｜${escapeHtml(plan.summary_text)}</div>
              <button class="btn btn-outline btn-sm js-preview-plan-map" data-plan-idx="${idx}" type="button">${iconSvg("map", 14)} 地圖預覽路線</button>
            </div>
            ${legsHtml}
            ${transferFoodHtml(plan, directTo)}
          </div>
        </div>
      `;
    })
    .join("");

  resultsEl.innerHTML = summaryBanner + cardsHtml;
  showTransitAlerts(document.getElementById("plan-transit-alerts"), planSystems(plans));

  resultsEl.querySelector("#btn-refresh-direct")?.addEventListener("click", () => {
    onRefresh();
    showToast("已更新最新公車＋捷運抵達時間");
  });

  resultsEl.querySelector("#btn-dest-food-plan")?.addEventListener("click", () => {
    if (onOpenFood && directTo) {
      onOpenFood({ label: `${directTo.name}周邊`, lat: directTo.lat, lon: directTo.lon });
    }
  });

  resultsEl.querySelectorAll(".js-preview-plan-map").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      const plan = plans[Number(btn.dataset.planIdx)];
      if (!plan) return;
      const payload = buildPlanPreviewPayload(plan, fromCoord, directTo);
      window.dispatchEvent(new CustomEvent("twtf:preview-plan", { detail: payload }));
    });
  });

  resultsEl.querySelector("#btn-board-alert-plan")?.addEventListener("click", () => {
    if (!directTo) return;
    if (!hasDirectBus) {
      const pole = firstBusLeg?.pole;
      const r0 = firstBusLeg?.routes?.[0];
      if (!pole) return;
      openBoardingModal({
        fromLat: pole.lat,
        fromLon: pole.lon,
        fromName: pole.name,
        toLat: r0.dest_lat,
        toLon: r0.dest_lon,
        toName: r0.dest_stop_name || "轉乘站",
        poleId: pole.pole_id || null,
        finalName: directTo.name,
      });
      return;
    }
    openBoardingModal({
      fromLat: fromCoord.lat,
      fromLon: fromCoord.lon,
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
        finalName: item.hasTransfer ? directTo?.name || "" : "",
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
      onOpenRoute(row.dataset.route, row.dataset.gb, "direct", row.dataset.stop);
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
      if (!onOpenFood) return;
      onOpenFood({ label: `${btn.dataset.name}周邊`, lat: Number(btn.dataset.lat), lon: Number(btn.dataset.lon) });
    });
  });

  resultsEl.querySelectorAll(".js-plan-lock-pole").forEach((btn) => {
    btn.addEventListener("click", () => {
      const entry = polesToLock[Number(btn.dataset.pidx)];
      if (!entry || !onLockMap) return;
      const topRoute = entry.routes?.[0];
      onLockMap({
        routeKey: topRoute?.route_key || "",
        routeName: `${entry.pole.name}（${entry.routes.length}路）`,
        goBack: topRoute?.go_back || "0",
        headsign: `往 ${directTo?.name || "目的地"}`,
        targetStop: entry.pole,
        sideCheck: entry.side_check ? { ...entry.side_check, route: topRoute?.route_name } : null,
        oppositeStop: null,
      });
    });
  });
}

export function renderDirectResults(data, ctx) {
  const { directFrom, directTo, onRefresh, onOpenRoute, onLockMap } = ctx;
  const resultsEl = document.getElementById("direct-results");
  const poles = data.poles || [];
  const fromLabel = directFrom ? directFrom.name : "目前位置";

  if (!poles.length) {
    resultsEl.innerHTML = `
      <div class="card empty-state">
        從「${escapeHtml(fromLabel)}」550m 內找不到一班直達「${escapeHtml(directTo?.name || "終點")}」的雙北公車。<br/>
        建議取消「直達公車」改看多元轉乘方案。
      </div>
    `;
    return;
  }

  const summaryBanner = `
    <div class="status-banner verified" style="margin-bottom:10px;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
      <span>共找到 <strong>${poles.length}</strong> 根可上車站牌・<strong>${data.total_direct_routes}</strong> 條直達公車（每 20 秒更新）</span>
      <div style="display:flex;gap:6px;flex-wrap:wrap;">
        ${directTo ? `<button id="btn-board-alert-direct" class="btn btn-primary btn-sm" type="button">有車提醒上車</button>` : ""}
        ${directTo ? `<a class="btn btn-outline btn-sm" href="${buildWalkNavUrl(directTo.lat, directTo.lon, directTo.name)}" target="_blank" rel="noopener">導航終點</a>` : ""}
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
        <div class="route-row js-direct-open-route" data-route="${escapeHtml(r.route_key)}" data-gb="${escapeHtml(r.go_back || r.dest_go_back)}" data-stop="${escapeHtml(r.stop_key || "")}">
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
            <button class="btn btn-outline btn-sm js-direct-route-alight" data-aidx="${aIdx}" type="button">下車提醒</button>
            <span style="color:var(--text-muted);font-weight:700;font-size:12px;">站序 ›</span>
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
                  <span>${escapeHtml(pole.name)}</span>
                  <span class="dir-badge">${escapeHtml(pole.compass?.label || "")}</span>
                </div>
                <div class="meta-line">
                  步行 ${pole.distance_m}m（約 ${pole.walk_min} 分）${pole.address ? `｜${escapeHtml(pole.address)}` : ""}
                </div>
                <div style="font-size:12.5px;font-weight:700;color:var(--ok-text);margin-top:4px;">
                  ${escapeHtml(pole.summary)}
                </div>
              </div>
            </div>
            <div style="display:flex;gap:6px;margin-top:8px;flex-wrap:wrap;">
              <a class="btn btn-primary btn-sm" href="${buildWalkNavUrl(pole.lat, pole.lon, pole.name)}" target="_blank" rel="noopener">導航去站牌</a>
              <button class="btn btn-outline btn-sm js-direct-lock-pole" data-pidx="${pIdx}" type="button">地圖鎖定站牌</button>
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
    onRefresh();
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
      onOpenRoute(row.dataset.route, row.dataset.gb, "direct", row.dataset.stop);
    });
  });

  resultsEl.querySelectorAll(".js-direct-lock-pole").forEach((btn) => {
    btn.addEventListener("click", () => {
      const pole = poles[Number(btn.dataset.pidx)];
      if (!pole || !onLockMap) return;
      const topRoute = pole.routes?.[0];
      onLockMap({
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
