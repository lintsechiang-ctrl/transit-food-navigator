/** "附近新店": watch areas, newly detected shops, and the unread red dot. */

import { apiFetch, buildWalkNavUrl, escapeHtml, safeHttpUrl, showToast } from "./api.js";
import { getFoodAnchor, openPlaceAnalysisModal } from "./food.js";
import { locationIsDefault } from "./location.js";
import { currentLocationPreset, pickPlace } from "./place-picker.js";

const SEEN_KEY = "twtf_new_shops_seen_at";
let data = { areas: [], shops: [], max_areas: 4, places_configured: true };

function getSeenAt() {
  try {
    return Number(localStorage.getItem(SEEN_KEY)) || 0;
  } catch {
    return 0;
  }
}

function markAllSeen() {
  const newest = Math.max(0, ...data.shops.map((s) => s.first_seen || 0));
  try {
    localStorage.setItem(SEEN_KEY, String(newest));
  } catch {
    /* storage unavailable: the dot just reappears next visit */
  }
  updateBadges();
}

function unreadCount() {
  if (data.restricted) return 0;
  const seenAt = getSeenAt();
  return (data.shops || []).filter((s) => (s.first_seen || 0) > seenAt).length;
}

function daysAgoText(ts) {
  const days = Math.floor((Date.now() / 1000 - ts) / 86400);
  return days <= 0 ? "今天發現" : `${days} 天前發現`;
}

function updateBadges() {
  const unread = unreadCount();
  const navBtn = document.querySelector('.nav-btn[data-tab="food"]');
  if (navBtn) {
    let dot = navBtn.querySelector(".nav-dot");
    if (unread && !dot) {
      dot = document.createElement("span");
      dot.className = "nav-dot";
      navBtn.appendChild(dot);
    } else if (!unread && dot) {
      dot.remove();
    }
    navBtn.setAttribute("aria-label", unread ? `找美食（${unread} 家新店）` : "找美食");
  }

  const bar = document.getElementById("food-new-shops-bar");
  if (!bar) return;
  if (data.restricted) {
    bar.style.display = "none";
    return;
  }
  bar.style.display = "";
  if (!data.areas.length) {
    bar.innerHTML = "🆕 設定常去的區域，自動發現新開的店 ›";
  } else if (!data.shops.length) {
    bar.innerHTML = `🆕 附近新店：目前沒有新發現（關注 ${data.areas.length} 個區域）›`;
  } else {
    bar.innerHTML = `🆕 附近新店 <strong>${data.shops.length}</strong> 家${unread ? `<span class="new-badge">${unread} 家未看</span>` : ""} ›`;
  }
}

function shopCardHtml(s, idx) {
  const rating = s.rating != null ? `⭐ <strong>${s.rating}</strong>（${s.review_count ?? 0}）` : `🏷️ ${escapeHtml(s.type_label || "餐飲")}`;
  const isUnread = (s.first_seen || 0) > getSeenAt();
  return `
    <div class="card food-card">
      <div class="food-card-title">
        <span class="food-card-name">${escapeHtml(s.name)}</span>
        ${isUnread ? '<span class="new-badge">NEW</span>' : ""}
      </div>
      <div class="food-facts">
        <span class="food-fact">${rating}</span><span class="food-dot">・</span>
        <span class="food-fact">📍 ${escapeHtml(s.area_name)} ${s.distance_m}m</span>
      </div>
      <div class="food-tags">
        <span class="food-tag">${escapeHtml(daysAgoText(s.first_seen))}</span>
        <span class="food-tag">${escapeHtml(s.reason)}</span>
      </div>
      ${s.address ? `<div class="meta-line">${escapeHtml(s.address)}</div>` : ""}
      <div class="food-card-actions">
        <button class="btn btn-primary btn-sm js-new-shop-analyze" data-idx="${idx}" type="button">✨ 必點・價格・現況</button>
        <a class="btn btn-dark btn-sm" href="${buildWalkNavUrl(s.lat, s.lon, s.name)}" target="_blank" rel="noopener">🧭 導航</a>
        <a class="btn btn-outline btn-sm" href="${escapeHtml(safeHttpUrl(s.google_maps_url))}" target="_blank" rel="noopener">🗺️ 地圖</a>
      </div>
    </div>
  `;
}

function renderPanel() {
  const bodyEl = document.getElementById("food-modal-body");
  const anchor = getFoodAnchor();
  const maxAreas = data.max_areas || 4;
  const canAdd = data.areas.length < maxAreas;
  const lastScan = data.last_scan ? new Date(data.last_scan * 1000).toLocaleString("zh-TW", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "尚未掃描";

  let html = "";
  if (!data.places_configured) {
    html += `<div class="food-source-note">新店偵測需要 Google 地圖資料來源，目前未啟用。</div>`;
  }

  html += `
    <div class="card new-shop-areas">
      <div class="new-shop-section-title">📌 關注區域（${data.areas.length} / ${maxAreas} 區・每 3 天自動檢查 800m）</div>
      ${
        data.areas.length
          ? data.areas
              .map(
                (a) => `
            <div class="new-shop-area-row">
              <span>${escapeHtml(a.name)}${a.ready ? "" : '<span class="meta-line">（下次掃描建立基準）</span>'}</span>
              <button class="btn btn-soft btn-sm js-remove-area" data-id="${escapeHtml(a.id)}" data-name="${escapeHtml(a.name)}" type="button" aria-label="刪除 ${escapeHtml(a.name)}">✕</button>
            </div>`
              )
              .join("")
          : '<div class="meta-line">還沒有關注區域。把公司、家附近設進來，有新店就會出現在這裡。</div>'
      }
      ${
        canAdd
          ? `<button id="btn-add-area" class="btn btn-primary new-shop-add-btn" type="button">＋ 新增關注區域</button>
            <div class="meta-line">最多可設 ${maxAreas} 區（空著不會消耗額度），兩區需相距 200m 以上。</div>`
          : `<div class="meta-line">已達 ${maxAreas} 個上限。</div>`
      }
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-top:8px;">
        <span class="meta-line" style="margin:0;">最後掃描：${escapeHtml(lastScan)}</span>
        ${
          data.areas.length && data.places_configured
            ? `<button id="btn-scan-now" class="btn btn-outline btn-sm" type="button">🔄 立即掃描</button>`
            : ""
        }
      </div>
    </div>
  `;

  if (data.scan_error) html += `<div class="food-source-note">${escapeHtml(data.scan_error)}</div>`;

  if (data.shops.length) {
    html += data.shops.map((s, i) => shopCardHtml(s, i)).join("");
    html += `<div class="food-source-note">依「新出現在 Google 地圖、評論數還很少」判斷，可能包含換名或剛被登錄的老店。</div>`;
  } else if (data.areas.length) {
    html += `<div class="food-source-note">目前沒有新發現。第一次掃描會先記下現有店家當作基準，之後新出現的店才會列在這裡。</div>`;
  }

  bodyEl.innerHTML = html;

  bodyEl.querySelector("#btn-scan-now")?.addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    btn.textContent = "⏳ 掃描中...";
    try {
      const res = await apiFetch("/api/food/new-shops/scan", { method: "POST" });
      data = res;
      updateBadges();
      renderPanel();
      if (res.scan_error) {
        showToast(`⚠️ ${res.scan_error}`, 5000);
      } else if (res.scanned_now) {
        showToast(`✅ 掃描完成！共找到 ${res.shops?.length || 0} 家新店`);
      } else {
        showToast("⏳ 1 小時內剛掃描過，目前已是最新資料");
      }
    } catch (err) {
      showToast(err.message || "掃描失敗，請稍後再試");
      btn.disabled = false;
      btn.textContent = "🔄 立即掃描";
    }
  });

  bodyEl.querySelector("#btn-add-area")?.addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    const picked = await pickPlace({
      title: "＋ 新增關注區域",
      subtitle: "每 3 天檢查這裡方圓 800m 有沒有新開的店",
      placeholder: "例：捷運市政府站、公司地址",
      presets: [
        currentLocationPreset(locationIsDefault()),
        Number.isFinite(anchor.lat) ? { icon: "🍽️", ...anchor, name: anchor.label, label: `美食頁目前基準點：${anchor.label}` } : null,
      ].filter(Boolean),
    });
    if (!picked) return;
    const name = String(picked.name || "關注區域").slice(0, 20);
    btn.disabled = true;
    try {
      data = await apiFetch("/api/food/watch-areas", {
        method: "POST",
        body: JSON.stringify({ name, lat: picked.lat, lon: picked.lon }),
      });
      showToast(`已加入關注區域「${name}」`);
      updateBadges();
      renderPanel();
    } catch (err) {
      showToast(err.message);
      btn.disabled = false;
    }
  });

  bodyEl.querySelectorAll(".js-remove-area").forEach((btn) => {
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      try {
        const nm = btn.dataset.name ? `?name=${encodeURIComponent(btn.dataset.name)}` : "";
        data = await apiFetch(`/api/food/watch-areas/${encodeURIComponent(btn.dataset.id)}${nm}`, { method: "DELETE" });
        updateBadges();
        renderPanel();
      } catch (err) {
        if ((err.message || "").includes("找不到")) {
          await refreshNewShops();
          renderPanel();
          showToast("已同步最新關注區域清單");
        } else {
          showToast(err.message);
          btn.disabled = false;
        }
      }
    });
  });

  bodyEl.querySelectorAll(".js-new-shop-analyze").forEach((btn) => {
    btn.addEventListener("click", () => {
      const shop = data.shops[Number(btn.dataset.idx)];
      if (shop) openPlaceAnalysisModal(shop, false);
    });
  });
}

function openPanel() {
  const modal = document.getElementById("food-modal");
  document.getElementById("food-modal-title").textContent = "🆕 附近新開的店";
  document.getElementById("food-modal-sub").textContent = data.shops.length
    ? `近 30 天發現 ${data.shops.length} 家`
    : "設定常去的區域，自動發現新店";
  renderPanel();
  modal.classList.add("open");
  // Opening the panel counts as having seen everything currently listed
  markAllSeen();
}

export async function refreshNewShops() {
  try {
    data = await apiFetch("/api/food/new-shops");
    updateBadges();
  } catch {
    /* PIN prompt / offline: keep the previous state silently */
  }
}

export function initNewShops({ skipInitialFetch = false } = {}) {
  document.getElementById("food-new-shops-bar")?.addEventListener("click", openPanel);
  updateBadges();
  if (!skipInitialFetch) refreshNewShops();
}
