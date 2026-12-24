/** Metro / THSR / TRA disruption notices shown above the pages and plans they affect. */

import { apiFetch, escapeHtml } from "./api.js";

/** Systems used by these plans, for /api/transit/alerts. */
export function planSystems(plans) {
  const out = new Set();
  for (const plan of plans || []) {
    for (const leg of plan.legs || []) {
      if (leg.type === "intercity_rail" && leg.mode) out.add(leg.mode);
      if (leg.type === "mrt") for (const s of leg.segments || []) out.add(s.system || leg.from_station?.system || "TRTC");
    }
  }
  return [...out].sort();
}

export function transitAlertsHtml(alerts) {
  return (alerts || [])
    .map(
      (a) => `<div class="status-banner warning" role="status">
        <strong>⚠️ ${escapeHtml(a.system_name)}：${escapeHtml(a.title)}</strong>
        ${a.text ? `<div>${escapeHtml(a.text)}</div>` : ""}
        ${a.updated_at ? `<div class="meta-line" style="margin:0;">官方公告・${escapeHtml(a.updated_at)}</div>` : ""}
      </div>`
    )
    .join("");
}

const cache = new Map(); // systems -> {at, html}
const CACHE_MS = 5 * 60 * 1000;

/** Fill el with the notices of these systems; the page never waits for them. */
export async function showTransitAlerts(el, systems) {
  if (!el) return;
  const key = systems.join(",");
  el.dataset.systems = key;
  const hit = cache.get(key);
  if (!key) {
    el.innerHTML = "";
    return;
  }
  el.innerHTML = hit ? hit.html : "";
  if (hit && Date.now() - hit.at < CACHE_MS) return;
  try {
    const data = await apiFetch(`/api/transit/alerts?systems=${encodeURIComponent(key)}`);
    const html = transitAlertsHtml(data.alerts);
    cache.set(key, { at: Date.now(), html });
    if (el.dataset.systems === key) el.innerHTML = html;
  } catch {
    // Notices are extra information: the page works without them
  }
}
