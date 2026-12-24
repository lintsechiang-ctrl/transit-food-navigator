// Pure helpers for rendering trip plans (no DOM), shared by bus.js and the unit tests.
import { escapeHtml } from "./api.js";

/** Metro / light-rail station label: 捷運古亭站, 輕軌駁二蓬萊站, 機捷環北站 (no doubled 站). */
export function metroStationLabel(st) {
  const name = st?.name || "";
  const prefix = { KLRT: "輕軌", NTDLRT: "輕軌", NTALRT: "輕軌", TYMC: "機捷" }[st?.system] || "捷運";
  return `${prefix}${name}${name.endsWith("站") ? "" : "站"}`;
}

/** 🚇 捷運 / 🚈 輕軌 / 🚇 捷運＋輕軌 / 🚇 機場捷運 for a metro leg. */
export function metroLegTitle(leg) {
  const lines = new Set((leg?.segments || []).map((s) => s.line));
  const isLight = (l) => l === "KL_C" || l === "V" || l === "K";
  if (lines.size && [...lines].every(isLight)) return "🚈 輕軌";
  if ([...lines].some(isLight)) return "🚇 捷運＋輕軌";
  if (lines.size && [...lines].every((l) => l === "A")) return "🚇 機場捷運";
  return "🚇 捷運";
}

/** Stops passed on a city bus outside Taipei (no route page there): a fold-out list. */
export function viaStopsHtml(r) {
  const stops = r?.via_stops || [];
  if (!r?.nationwide || stops.length < 2) return "";
  return `<details class="via-stops"><summary>經過 ${Number(r.stops_count) || stops.length - 1} 站（看站名）</summary><div>${stops
    .map((n) => escapeHtml(n))
    .join(" › ")}</div></details>`;
}

/**
 * Countdown to show for a route on a leg. At a transfer stop the live countdown is about a bus that
 * may leave before the rider gets there, so show the wait after arriving, or the usual headway.
 */
export function legEta(r, leg, isTransfer) {
  const sec = r.eta?.seconds;
  if (!isTransfer || leg.reach_min == null || r.eta?.status === "scheduled" || r.eta?.status === "timetable") return r.eta;
  const waitMin = sec == null ? null : Math.round((sec - leg.reach_min * 60) / 60);
  const label = waitMin != null && waitMin >= 1 ? `到站後 ${waitMin} 分` : `約每 ${r.est_headway_min || 12} 分`;
  return { seconds: null, status: "scheduled", label, catchable: waitMin != null && waitMin >= 1 };
}

/** How to tell at the stop that this is the right side of the road: the next stop on the sign. */
export function sideCheckHtml(next, wrongNext, routeName = "") {
  if (!next) return "";
  const wrong = wrongNext && wrongNext !== next
    ? `<div class="side-check-bad">❌ 如果寫的是<strong>${escapeHtml(wrongNext)}</strong>，就是站錯邊，請到馬路對面</div>`
    : "";
  return `<div class="side-check"><div class="side-check-ok">✅ 站牌上${routeName ? ` ${escapeHtml(routeName)} ` : ""}的下一站是<strong>${escapeHtml(next)}</strong>就對了</div>${wrong}</div>`;
}

/** Automatic refresh: plans already on screen keep their places, new ones go last. */
export function keepPlanOrder(plans, shownIds) {
  const pos = new Map((shownIds || []).map((id, i) => [id, i]));
  return plans
    .map((p, i) => ({ p, k: pos.has(p.id) ? pos.get(p.id) : pos.size + i }))
    .sort((a, b) => a.k - b.k)
    .map((x) => x.p);
}
