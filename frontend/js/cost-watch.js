/** Settings-page cloud cost watch: free tier vs. free-trial credit vs. owed, and the trial end date */

import { escapeHtml } from "./api.js";

/** Days from today (Taipei calendar day) to a YYYY-MM-DD date; null when not a valid date. */
export function daysUntil(isoDate, now = new Date()) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(isoDate || "").trim());
  if (!m) return null;
  const end = Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  if (Number.isNaN(end)) return null;
  const tp = new Date(now.getTime() + 8 * 3600 * 1000); // Asia/Taipei, no DST
  const today = Date.UTC(tp.getUTCFullYear(), tp.getUTCMonth(), tp.getUTCDate());
  return Math.round((end - today) / 86400000);
}

/** Every Google Cloud service this month: free tier vs. past it (paid by trial credit) vs. owed. */
export function cloudCostHtml(billing) {
  if (!billing || billing.status !== "ok") return "";
  const s = billing.services;
  const days = daysUntil(billing.trial_ends);
  const cur = escapeHtml((s && s.currency) || billing.currency || "");
  const n = (v) => {
    const x = Number(v) || 0;
    return x === 0 ? "0" : x < 0.01 ? "< 0.01" : x.toFixed(2);
  };
  const trial =
    days === null
      ? `<div class="meta-line">試用期結束日：未設定（到 Google Cloud Console「帳單 → 總覽」查看後，填進 .env 的 FREE_TRIAL_ENDS，例如 2027-03-01）。</div>`
      : days < 0
      ? `<div class="loc-status is-warn">⏰ 免費試用已在 ${escapeHtml(billing.trial_ends)} 結束：雲端備援與 Google 店家資料會停止，家裡主機與免費資料（OSM）照常運作，不會扣款。</div>`
      : days <= 14
      ? `<div class="loc-status is-warn">⏰ 免費試用剩 ${days} 天（${escapeHtml(billing.trial_ends)}）：到期後雲端備援會停止，不會扣款；家裡主機照常運作。</div>`
      : `<div class="meta-line">免費試用到 ${escapeHtml(billing.trial_ends)}（剩 ${days} 天）。到期後雲端備援會停止，不會扣款。</div>`;
  if (!s) {
    return `
      <div class="usage-cloud-cost">
        <div class="meta-line">☁️ 雲端各服務費用：雲端更新後才會顯示。</div>
        ${trial}
      </div>`;
  }
  const owed = s.owed_alert
    ? `<div class="loc-status is-warn">⚠️ 本月有沒被抵免的費用 ${n(s.owed)} ${cur}，請到 GCP 帳單頁確認。</div>`
    : "";
  const beyond = s.beyond_alert
    ? `<div class="loc-status is-warn">⚠️ 本月有 ${n(s.beyond_free)} ${cur} 超出免費額度，目前由試用金支付（不會扣款）。</div>`
    : `<div class="meta-line">本月所有服務都在免費額度內。</div>`;
  const rows = (s.rows || [])
    .filter((r) => r.beyond_free > 0 || r.trial > 0 || r.owed > 0)
    .map(
      (r) => `
        <div class="usage-head is-warn"><span>${escapeHtml(r.service)}</span><span>超出免費 ${n(r.beyond_free)}・試用金 ${n(r.trial)}</span></div>`
    )
    .join("");
  return `
      <details class="settings-advanced usage-cloud-cost"${s.owed_alert || s.beyond_alert || (days !== null && days <= 14) ? " open" : ""}>
        <summary>☁️ 雲端各服務費用（本月，${cur}）</summary>
        ${owed}
        ${beyond}
        ${rows}
        ${trial}
        <div class="meta-line">免費額度抵掉 ${n((s.rows || []).reduce((a, r) => a + (r.free_tier || 0), 0))}、試用金用掉 ${n(s.trial_used)}、實際應付 ${n(s.owed)}。帳單通常慢幾小時到一天。</div>
      </details>`;
}
