// Pure helpers for rendering trip plans (no DOM), shared by bus.js and the unit tests.
import { escapeHtml } from "./api.js";

/** Metro / light-rail station label: 捷運古亭站, 輕軌駁二蓬萊站, 機捷環北站 (no doubled 站). */
export function metroStationLabel(st) {
  const name = st?.name || "";
  const prefix = { KLRT: "輕軌", TYMC: "機捷" }[st?.system] || "捷運";
  return `${prefix}${name}${name.endsWith("站") ? "" : "站"}`;
}

/** 🚇 捷運 / 🚈 輕軌 / 🚇 捷運＋輕軌 / 🚇 機場捷運 for a metro leg. */
export function metroLegTitle(leg) {
  const lines = new Set((leg?.segments || []).map((s) => s.line));
  if (lines.size && [...lines].every((l) => l === "KL_C")) return "🚈 輕軌";
  if (lines.has("KL_C")) return "🚇 捷運＋輕軌";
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

/** Automatic refresh: plans already on screen keep their places, new ones go last. */
export function keepPlanOrder(plans, shownIds) {
  const pos = new Map((shownIds || []).map((id, i) => [id, i]));
  return plans
    .map((p, i) => ({ p, k: pos.has(p.id) ? pos.get(p.id) : pos.size + i }))
    .sort((a, b) => a.k - b.k)
    .map((x) => x.p);
}
