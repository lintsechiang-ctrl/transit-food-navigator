/** App entrypoint: tab navigation, cross-module wiring, settings, and PWA registration */

import {
  apiFetch,
  escapeHtml,
  getFavoriteRoutes,
  getFavoriteStops,
  rememberPeerApiUrl,
  resetPrimaryCooldown,
  setPrimaryApiUrl,
  setSecondaryApiUrl,
  showToast,
  state,
} from "./api.js";
import { cloudCostHtml } from "./cost-watch.js";
import { iconSvg } from "./icons.js";
import { THEME_CHOICES, getThemeChoice, initTheme, setThemeChoice } from "./theme.js";
import {
  focusCoordinatesOnMap,
  initMapModule,
  invalidateMapSize,
  locateUser,
  lockRouteDirectionOnMap,
  previewPlanOnMap,
  setMapTileLayer,
} from "./map.js";
import { initBusModule, openBusRoute, resumeBusAutoRefresh, stopBusAutoRefresh } from "./bus.js";
import { ensureMrtLoaded, initMrtModule, openMrtStation, resumeMrtAutoRefresh, stopMrtAutoRefresh } from "./mrt.js";
import { initFoodModule, searchFood, setFoodAnchorAndSearch } from "./food.js";
import { initNewShops, refreshNewShops } from "./new-shops.js";
import { startLocationTracking } from "./location.js";
import { initAlertsModule, refreshAlerts } from "./alerts.js";
import { openPushCheck } from "./push-check.js";
import { initBackNavigation, noteTabChange } from "./nav-history.js";
import { getSignedInUser, initSync, lastSyncAt, renderGoogleButton, signOut, syncNow } from "./sync.js";

function switchTab(tabName, { fromBack = false } = {}) {
  const prevTab = document.querySelector(".nav-btn.active")?.dataset.tab;
  if (!fromBack) noteTabChange(prevTab, tabName);
  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tabName);
  });
  document.querySelectorAll(".view").forEach((v) => {
    v.classList.toggle("active", v.id === `view-${tabName}`);
  });

  if (tabName !== "bus") stopBusAutoRefresh();
  if (tabName !== "mrt") stopMrtAutoRefresh();

  if (tabName === "map") {
    invalidateMapSize();
  } else if (tabName === "bus") {
    resumeBusAutoRefresh();
  } else if (tabName === "mrt") {
    resumeMrtAutoRefresh();
  } else if (tabName === "food") {
    const resEl = document.getElementById("food-results");
    if (!resEl.innerHTML.trim()) {
      searchFood();
    }
  } else if (tabName === "settings") {
    renderSettings();
  }
}

/** Google Places counters, one per billing item (each has its own free allowance). */
function placesSkuMetersHtml(places, hostLabel, meter) {
  if (!places) return "";
  if (!places.skus) {
    // Older backend: one shared counter
    return `<div class="meta-line" style="margin:6px 0 2px;">「${hostLabel}」自己的計數：</div>${meter("Google 地圖查詢", places)}`;
  }
  const entries = Object.entries(places.skus).filter(([, u]) => u.in_use !== false);
  const tight = places.skus[places.tightest];
  const tightPct = tight && tight.monthly_limit ? Math.round((tight.used_month / tight.monthly_limit) * 100) : 0;
  const anyFull = entries.some(([, u]) => u.exhausted);
  const mode = tight?.mode || "local";
  const intro =
    mode === "shared"
      ? `🔗 共用即時計數：每個計費項目可用免費額度的八成（本機主機和雲端合用同一份；只用雲端時雲端可用整份）。`
      : mode === "shared_offline"
      ? `⚠️ 共用計數暫時連不上，「${hostLabel}」先用自己的固定份額（本機 7 成、雲端 3 成），恢復後自動補記。`
      : `「${hostLabel}」還沒連上共用計數，先用自己的固定份額（本機 7 成、雲端 3 成；雲端有 Firestore 時會自動連上）。`;
  const rows = entries
    .map(([, u]) => {
      const mine = mode === "shared" && u.host_used_month != null ? `<div class="meta-line">這台本月 ${u.host_used_month} 次</div>` : "";
      return meter(escapeHtml(u.label), u) + mine;
    })
    .join("");
  return `
      <div class="meta-line" style="margin:6px 0 2px;">${intro}</div>
      <details class="settings-advanced usage-skus"${anyFull ? " open" : ""}>
        <summary>Google 地圖各項目（最吃緊：${escapeHtml(tight?.label || "—")} ${tightPct}%）</summary>
        ${rows}
      </details>`;
}

/** Google's bill (BigQuery billing export) next to the counters: is the counting right? */
function billingCheckHtml(billing, check) {
  if (!billing) return "";
  if (billing.status === "not_enabled") {
    return `<div class="meta-line">🧾 帳單對帳（選用）：Google 帳單匯出尚未開啟（步驟見 GitHub README「帳單對帳」一節）。</div>`;
  }
  if (billing.status === "waiting") {
    return `<div class="meta-line">🧾 帳單對帳：帳單匯出已開啟，正在等 Google 匯入第一批資料（通常幾小時到一天）。</div>`;
  }
  if (billing.status !== "ok" || !check) {
    return `<div class="meta-line">🧾 帳單對帳：暫時讀不到帳單資料${billing.error ? `（${escapeHtml(billing.error)}）` : ""}。</div>`;
  }
  const exported = Number(check.exported_until);
  const until = exported
    ? new Date(exported * 1000).toLocaleString("zh-TW", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" })
    : "—";
  const rows = check.rows
    .map(
      (r) => `
        <div class="usage-head${r.billed_higher ? " is-warn" : ""}"><span>${escapeHtml(r.label || r.sku)}</span><span>計數 ${r.counter}・帳單 ${r.billed}${r.billed_higher ? " ⚠️" : ""}</span></div>`
    )
    .join("");
  const unexpected = check.unexpected.length
    ? `<div class="loc-status is-warn">⚠️ 帳單出現程式沒在計數的項目：${check.unexpected.map((u) => `${escapeHtml(u.label || u.sku)} ${u.billed} 次`).join("、")}</div>`
    : "";
  const flagged = check.rows.some((r) => r.billed_higher);
  const charged = check.charged
    ? `<div class="loc-status is-warn">⚠️ 本月帳單有實際扣款：${check.net_cost} ${escapeHtml(check.currency || "")}，請檢查 GCP 帳單頁。</div>`
    : `<div class="meta-line">本月實際扣款：0 ${escapeHtml(check.currency || "")}</div>`;
  return `
      <details class="settings-advanced usage-billing"${flagged || check.charged || check.unexpected.length ? " open" : ""}>
        <summary>🧾 Google 帳單對帳（本月，帳單資料到 ${until}）</summary>
        ${charged}
        ${unexpected}
        ${rows}
        <div class="meta-line">帳單通常比實際慢幾小時到一天，所以「計數」比「帳單」多是正常的；帳單明顯比計數多（⚠️）代表有查詢算錯項目。</div>
        ${flagged ? `<div class="loc-status is-warn">⚠️ 有項目的帳單次數比計數器多，可能有功能算錯計費項目，請到 GitHub 回報問題（issue）。</div>` : ""}
      </details>`;
}

/** Gemini calls of the mail-digest Apps Script (same key, own allowance) and the total. */
function geminiMailHtml(food, mail, meter) {
  if (!mail || (!mail.used_month && !mail.used_today)) {
    return mail ? `<div class="meta-line">✉️ 外部程式（共用 Gemini 金鑰）：本月還沒有回報。</div>` : "";
  }
  const shared = mail.mode === "shared" ? "兩台合計" : "這台";
  const foodToday = food?.used_today ?? 0;
  return `
      ${meter(`外部程式（${shared}）`, mail)}
      <div class="meta-line">同一把 Gemini 金鑰今天：美食（這台）${foodToday} 次＋外部程式（${shared}）${mail.used_today} 次＝${foodToday + mail.used_today} 次（兩者各有自己的上限）。</div>`;
}

/** Free-quota meters: how much of today's / this month's safe budget is used. */
function usageCardHtml(usage) {
  if (state.features?.pin_role === "guest") {
    return `
      <div class="card">
        <div style="font-weight:700;">👥 親友訪客模式</div>
        <div class="meta-line" style="margin-top:4px;">可使用大眾運輸、路線規劃與美食搜尋分析；你的收藏、筆記與地點僅存在這台裝置，與主帳號完全獨立。</div>
      </div>`;
  }
  if (!usage) return "";
  const meter = (label, u) => {
    if (!u) return "";
    const pct = u.monthly_limit ? Math.min(100, Math.round((u.used_month / u.monthly_limit) * 100)) : 0;
    const level = u.exhausted ? "is-full" : pct >= 80 ? "is-high" : "";
    return `
      <div class="usage-row">
        <div class="usage-head"><span>${label}</span><span>今天 ${u.used_today}/${u.daily_limit}・本月 ${u.used_month}/${u.monthly_limit}</span></div>
        <div class="usage-bar ${level}" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100" aria-label="${label}本月用量"><span style="width:${pct}%"></span></div>
      </div>`;
  };
  const role = state.features?.host_role;
  const hostLabel = role === "cloud" ? "☁️ 雲端備援主機" : role === "home" ? "💻 本機主機" : "目前主機";
  const g = usage.places?.google;
  const methods = usage.places?.methods;
  const METHOD_LABELS = { SearchNearby: "附近搜尋", SearchText: "關鍵字／地點搜尋", GetPlace: "店家評論" };
  const official = g && methods && g.by_method
    ? (() => {
        // Google only splits by API method, so each row covers that method's billing items
        const t = new Date(g.as_of * 1000).toLocaleTimeString("zh-TW", { hour: "2-digit", minute: "2-digit" });
        const rows = Object.entries(methods)
          .map(([m, c]) => {
            const u = c.google || { today: 0, month: 0 };
            const pct = c.monthly_limit ? Math.min(100, Math.round((u.month / c.monthly_limit) * 100)) : 0;
            return `
          <div class="usage-row">
            <div class="usage-head"><span>${escapeHtml(METHOD_LABELS[m] || m)}</span><span>今天 ${u.today}/${c.daily_limit}・本月 ${u.month}/${c.monthly_limit}</span></div>
            <div class="usage-bar ${pct >= 80 ? "is-high" : ""}"><span style="width:${pct}%"></span></div>
          </div>`;
          })
          .join("");
        return `
        <div style="font-weight:600;margin:4px 0 2px;">✅ Google 官方統計（兩台合計）</div>
        ${rows}
        <div class="meta-line">與 GCP Console 指標相同，每 30 分鐘更新（${t}），會比實際用量慢幾分鐘。</div>`;
      })()
    : g
    ? (() => {
        const t = new Date(g.as_of * 1000).toLocaleTimeString("zh-TW", { hour: "2-digit", minute: "2-digit" });
        // Without the per-method split, compare against the smallest method cap (safe side)
        const capM = methods ? Math.min(...Object.values(methods).map((c) => c.monthly_limit)) : usage.places.total_monthly_limit;
        const capD = methods ? Math.min(...Object.values(methods).map((c) => c.daily_limit)) : usage.places.total_daily_limit;
        const pct = capM ? Math.min(100, Math.round((g.month / capM) * 100)) : 0;
        return `
        <div class="usage-row">
          <div class="usage-head"><span>✅ Google 官方統計（兩台合計${methods ? "，雲端更新後會分項顯示" : ""}）</span><span>今天 ${g.today}/${capD}・本月 ${g.month}/${capM}</span></div>
          <div class="usage-bar ${pct >= 80 ? "is-high" : ""}"><span style="width:${pct}%"></span></div>
          <div class="meta-line">與 GCP Console 指標相同，每 30 分鐘更新（${t}），會比實際用量慢幾分鐘。</div>
        </div>`;
      })()
    : `<div class="meta-line">尚未取得 Google 官方用量${role === "cloud" ? "（雲端服務帳戶需要 Monitoring 檢視權限）" : "（本機主機會向雲端取得，需要 .env 的 CLOUD_RUN_URL）"}，目前以各主機自己的計數為準。</div>`;
  const fs = state.features?.firestore;
  const firestoreWarn =
    role === "cloud" && fs && fs.ok === false
      ? `<div class="loc-status is-warn">⚠️ 雲端資料庫（Firestore）寫入失敗，用量紀錄在雲端休眠後會歸零：${escapeHtml(fs.error || "")}</div>`
      : "";
  return `
    <div class="card">
      <div style="font-weight:700;margin-bottom:6px;">💰 免費額度用量（超過上限會自動改用免費資料，不會扣款）</div>
      ${firestoreWarn}
      ${official}
      ${placesSkuMetersHtml(usage.places, hostLabel, meter)}
      ${billingCheckHtml(usage.billing, usage.billing_check)}
      ${cloudCostHtml(usage.billing)}
      ${meter("AI 食記分析", usage.gemini)}
      ${geminiMailHtml(usage.gemini, usage.gemini_mail, meter)}
      ${usage.exa ? meter("網路食記搜尋 Exa", usage.exa) : ""}
      ${usage.tavily ? meter("網路食記搜尋 Tavily", usage.tavily) : ""}
    </div>`;
}

async function refreshHealth() {
  try {
    const res = await apiFetch("/api/health");
    state.features = res.features;
    // Only this site's own backend says who its peer is (the peer's own answer names this site)
    if (state.activeBackend === "same_origin" && res.features?.peer_url) rememberPeerApiUrl(res.features.peer_url);
    state.usage = res.usage || null;
  } catch {
    state.features = null;
  }
}

const BACKUP_KEYS = [
  "twtf_commutes",
  "twtf_my_places",
  "twtf_fav_routes",
  "twtf_fav_stops",
  "twtf_food_favorites",
  "twtf_food_eaten",
  "twtf_food_notes",
  "twtf_food_hide_chains",
  "twtf_food_hide_extra",
  "twtf_theme",
  "twtf_map_layer",
];

function buildBackupPayload() {
  const data = {};
  for (const key of BACKUP_KEYS) {
    try {
      const val = localStorage.getItem(key);
      if (val !== null) data[key] = val;
    } catch {
      /* ignore */
    }
  }
  return { version: 1, exported_at: new Date().toISOString(), data };
}

function applyBackupPayload(rawText) {
  let parsed;
  try {
    parsed = JSON.parse(String(rawText || "").trim());
  } catch {
    throw new Error("備份格式不是有效的 JSON");
  }
  const data = parsed && typeof parsed === "object" && parsed.data && typeof parsed.data === "object" ? parsed.data : parsed;
  if (!data || typeof data !== "object" || Array.isArray(data)) {
    throw new Error("找不到可還原的資料欄位");
  }
  let count = 0;
  for (const key of BACKUP_KEYS) {
    if (Object.prototype.hasOwnProperty.call(data, key) && data[key] != null) {
      localStorage.setItem(key, String(data[key]));
      count++;
    }
  }
  if (!count) {
    throw new Error("備份檔內沒有符合的台灣通個人設定");
  }
  initTheme();
  return count;
}

/** Google account card: sign in to sync favourites, history and notes across devices. */
function accountCardHtml(f) {
  const user = getSignedInUser();
  if (!f.google_login && !user) {
    return `
    <div class="card">
      <div style="font-weight:700;margin-bottom:4px;">👤 Google 帳號同步</div>
      <div class="meta-line" style="margin-top:0;">這台主機還沒設定 Google 登入（選用，步驟見 GitHub README 第 4 節）。</div>
    </div>`;
  }
  if (user) {
    const at = lastSyncAt();
    const when = at ? new Date(at).toLocaleString("zh-TW", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "尚未完成";
    return `
    <div class="card">
      <div style="font-weight:700;margin-bottom:4px;">👤 Google 帳號同步</div>
      <div class="meta-line" style="margin-top:0;">已登入：<strong>${escapeHtml(user.email || "")}</strong></div>
      <div class="meta-line">收藏站牌／路線／餐廳、吃過紀錄、筆記、家與公司、常用路線會自動同步到同一個帳號的所有裝置。上次同步：${escapeHtml(when)}</div>
      <div class="backup-actions">
        <button id="btn-sync-now" class="btn btn-outline btn-sm" type="button">🔄 立即同步</button>
        <button id="btn-sign-out" class="btn btn-soft btn-sm" type="button">登出</button>
      </div>
    </div>`;
  }
  return `
    <div class="card">
      <div style="font-weight:700;margin-bottom:4px;">👤 Google 帳號同步</div>
      <div class="meta-line" style="margin-top:0;margin-bottom:8px;">登入後，收藏、吃過紀錄、筆記、家與公司會自動同步到你的其他手機和電腦。資料存在台灣通自己的資料庫，Google 只負責確認是你。</div>
      <div id="google-signin-btn"></div>
    </div>`;
}

async function renderSettings() {
  await refreshHealth();
  const f = state.features || {};
  const body = document.getElementById("settings-body");
  const subEl = document.getElementById("settings-header-sub");
  if (subEl) {
    const role = f.host_role;
    subEl.textContent =
      role === "home"
        ? "💻 目前連線：本機主機"
        : role === "cloud"
        ? "☁️ 目前連線：雲端備援主機"
        : "台灣通 PWA";
  }
  const favRoutes = getFavoriteRoutes();
  const favStops = getFavoriteStops();
  const webSearchList = Array.isArray(f.web_search) ? f.web_search : [];
  const webSearchLabel = webSearchList.length
    ? `已啟用（${webSearchList.map((s) => s.toUpperCase()).join(" / ")}）`
    : "未設定";

  const badge = (ok, yesText = "已啟用", noText = "未設定") =>
    `<span class="dir-badge" style="background:${ok ? "var(--ok-soft)" : "var(--warn-soft)"};color:${ok ? "var(--ok-text)" : "var(--warn-text)"};">${escapeHtml(ok ? yesText : noText)}</span>`;

  const themeChoice = getThemeChoice();
  body.innerHTML = `
    <div class="card">
      <div style="font-weight:700;margin-bottom:8px;">外觀主題（僅儲存於此裝置）</div>
      <div class="chips-row" style="padding:0;">
        ${THEME_CHOICES.map(
          (c) => `<button class="chip ${c.id === themeChoice ? "active" : ""}" data-theme-choice="${c.id}" type="button">${iconSvg(c.icon || "monitor", 15)}<span>${escapeHtml(c.label)}</span></button>`
        ).join("")}
      </div>
    </div>

    <div class="card">
      <div style="font-weight:700;margin-bottom:4px;">🔔 公車提醒通知</div>
      <div class="meta-line" style="margin-top:0;margin-bottom:8px;">切到別的畫面就收不到提醒？檢查是卡在哪一步。</div>
      <button id="btn-push-check-open" class="btn btn-outline btn-sm" type="button">通知檢查</button>
    </div>

    <div class="card">
      <div style="font-weight:700;margin-bottom:8px;">🔌 後端資料源連線狀態</div>
      <div class="route-row" style="cursor:default;"><span>雙北公車即時動態（免 Key）</span>${badge(f.bus_greater_taipei !== false)}</div>
      <div class="route-row" style="cursor:default;"><span>TDX 捷運進站動態</span>${badge(!!f.tdx_mrt)}</div>
      <div class="route-row" style="cursor:default;"><span>Google Places 店家驗證＆評論</span>${badge(!!f.google_places, "已啟用", "使用 OSM 預覽")}</div>
      <div class="route-row" style="cursor:default;"><span>免費網路食記搜尋（Exa / Tavily）</span>${badge(webSearchList.length > 0, webSearchLabel, "未設定")}</div>
      <div class="route-row" style="cursor:default;"><span>Gemini 食記整合＆必點推薦</span>${badge(!!f.gemini_food_ai)}</div>
      <div class="route-row" style="cursor:default;"><span>快取引擎</span><span class="dir-badge">${escapeHtml(f.cache_backend || "local")}</span></div>
    </div>
    ${usageCardHtml(state.usage)}

    <div class="card">
      <div style="font-weight:700;margin-bottom:8px;">🗺️ 地圖圖層切換（皆免費免 Key）</div>
      <div style="display:flex;gap:8px;">
        <button id="btn-layer-nlsc" class="btn ${state.mapLayer === "nlsc" ? "btn-primary" : "btn-outline"} btn-sm" type="button">國土測繪中心台灣地圖</button>
        <button id="btn-layer-osm" class="btn ${state.mapLayer === "osm" ? "btn-primary" : "btn-outline"} btn-sm" type="button">OpenStreetMap</button>
      </div>
    </div>


    <div class="card">
      <div style="font-weight:700;margin-bottom:6px;">★ 收藏站牌（${favStops.length}）＆ 路線（${favRoutes.length}）</div>
      <div class="meta-line">
        ${favStops.length ? favStops.map((s) => `${escapeHtml(s.name)}(${escapeHtml(s.compass?.short || "")})`).join("、") : "尚無收藏站牌"}
      </div>
      <div class="meta-line" style="margin-top:4px;">
        ${favRoutes.length ? favRoutes.map((r) => escapeHtml(r.name)).join("、") : "尚無收藏路線"}
      </div>
    </div>

    ${accountCardHtml(f)}

    <div class="card">
      <div style="font-weight:700;margin-bottom:4px;">📦 手動備份（不登入也能搬資料）</div>
      <div class="meta-line" style="margin-top:0;">包含收藏站牌／路線／餐廳、吃過紀錄、個人筆記與外觀設定（不含存取密碼 PIN）。</div>
      <div class="backup-actions">
        <button id="btn-backup-copy" class="btn btn-outline btn-sm" type="button">📋 複製備份 JSON</button>
        <button id="btn-backup-download" class="btn btn-outline btn-sm" type="button">⬇️ 下載備份檔</button>
        <button id="btn-backup-file" class="btn btn-soft btn-sm" type="button">📥 匯入檔案</button>
        <button id="btn-backup-paste" class="btn btn-soft btn-sm" type="button">📥 貼上還原</button>
      </div>
      <input id="backup-file-input" type="file" accept=".json,application/json" style="display:none;" />
    </div>

    <details class="settings-advanced"${(state.primaryApiUrl || state.secondaryApiUrl) && !["primary", "secondary"].includes(state.activeBackend) ? " open" : ""}>
      <summary>⚙️ 進階設定（主機網址、存取密碼）</summary>
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
        <div style="font-weight:700;">🖥️ 自己的主機（選用，只用雲端不必填）</div>
        ${
          !state.primaryApiUrl && !state.secondaryApiUrl
            ? state.activeBackend === "peer"
              ? `<span class="dir-badge" style="background:var(--warn-soft);color:var(--warn-text);">🟠 這個網站的後端無回應・另一台主機接手中</span>`
              : `<span class="dir-badge">☁️ 使用目前網站後端</span>`
            : state.activeBackend === "primary"
            ? `<span class="dir-badge" style="background:var(--ok-soft);color:var(--ok-text);">🟢 主要主機連線中</span>`
            : state.activeBackend === "secondary"
            ? `<span class="dir-badge" style="background:var(--ok-soft);color:var(--ok-text);">🖥️ 備援主機接手中</span>`
            : `<span class="dir-badge" style="background:var(--warn-soft);color:var(--warn-text);">🟠 主機無回應・雲端保底中</span>`
        }
      </div>
      <div class="meta-line" style="margin-top:0;margin-bottom:6px;">
        有用自己的電腦當主機（例如 Tailscale Funnel 網址）才需要填。依序嘗試：<strong>1. 主要主機</strong> ➔ <strong>2. 備援主機</strong> ➔ <strong>3. 目前開啟網站／Cloud Run</strong>（逾時 3.5 秒自動切換）。
      </div>
      <div class="search-box" style="margin-bottom:6px;">
        <span>💻</span>
        <input id="settings-primary-api" type="url" value="${escapeHtml(state.primaryApiUrl)}" placeholder="1. 主要主機網址（如 https://my-pc.xxx.ts.net）" />
      </div>
      <div class="search-box">
        <span>🖥️</span>
        <input id="settings-secondary-api" type="url" value="${escapeHtml(state.secondaryApiUrl)}" placeholder="2. 備援主機網址（選填，如 https://other-pc.xxx.ts.net）" />
      </div>
      <div style="display:flex;gap:8px;margin-top:8px;flex-wrap:wrap;">
        <button id="btn-save-primary-api" class="btn btn-primary btn-sm" type="button">儲存並測試連線</button>
        ${
          (state.primaryApiUrl || state.secondaryApiUrl) && state.activeBackend !== "primary"
            ? `<button id="btn-retry-primary-api" class="btn btn-outline btn-sm" type="button">↻ 立即重試主要主機</button>`
            : ""
        }
      </div>
    </div>

    <div class="card">
      <div style="font-weight:700;margin-bottom:6px;">🔐 個人存取密碼（若後端有設定 APP_ACCESS_PIN）</div>
      <div class="search-box">
        <input id="settings-pin-input" type="password" value="" autocomplete="off" placeholder="${state.pin ? "已設定存取密碼（輸入新值可覆蓋）" : "留空表示不啟用 PIN"}" />
        <button id="btn-save-pin" class="btn btn-primary btn-sm" type="button">儲存</button>
        ${state.pin ? `<button id="btn-clear-pin" class="btn btn-soft btn-sm" type="button">清除</button>` : ""}
      </div>
    </div>
    </details>
  `;

  body.querySelectorAll("[data-theme-choice]").forEach((btn) => {
    btn.addEventListener("click", () => {
      setThemeChoice(btn.dataset.themeChoice);
      body.querySelectorAll("[data-theme-choice]").forEach((b) => b.classList.toggle("active", b === btn));
    });
  });
  body.querySelector("#btn-push-check-open").addEventListener("click", openPushCheck);
  body.querySelector("#btn-layer-nlsc").addEventListener("click", () => {
    setMapTileLayer("nlsc");
    showToast("已切換為國土測繪中心台灣通用電子地圖");
    renderSettings();
  });
  body.querySelector("#btn-layer-osm").addEventListener("click", () => {
    setMapTileLayer("osm");
    showToast("已切換為 OpenStreetMap 圖層");
    renderSettings();
  });
  body.querySelector("#btn-save-pin").addEventListener("click", () => {
    const val = body.querySelector("#settings-pin-input").value.trim();
    if (!val && state.pin) {
      showToast("請輸入新密碼，或按「清除」移除密碼");
      return;
    }
    state.pin = val;
    state.pinPending = false;
    localStorage.setItem("twtf_pin", state.pin);
    showToast("已儲存存取密碼");
    renderSettings();
  });
  body.querySelector("#btn-clear-pin")?.addEventListener("click", () => {
    state.pin = "";
    state.pinPending = false;
    localStorage.removeItem("twtf_pin");
    showToast("已清除本機儲存的存取密碼");
    renderSettings();
  });
  body.querySelector("#btn-save-primary-api").addEventListener("click", async () => {
    const raw1 = body.querySelector("#settings-primary-api").value;
    const raw2 = body.querySelector("#settings-secondary-api").value;
    try {
      const saved1 = setPrimaryApiUrl(raw1);
      const saved2 = setSecondaryApiUrl(raw2);
      await refreshHealth();
      if (!saved1 && !saved2) {
        showToast("已切回目前網站預設後端");
      } else if (state.activeBackend === "primary") {
        showToast("已連上主要主機！");
      } else if (state.activeBackend === "secondary") {
        showToast("主要主機未回應，已自動連上備援主機！");
      } else {
        showToast("自訂主機暫無回應，目前由網站／雲端保底接手");
      }
      renderSettings();
    } catch (err) {
      showToast(err.message);
    }
  });
  body.querySelector("#btn-retry-primary-api")?.addEventListener("click", async () => {
    resetPrimaryCooldown();
    await refreshHealth();
    showToast(
      state.activeBackend === "primary"
        ? "已成功連回主要主機！"
        : "主要主機仍未回應，維持雲端備援"
    );
    renderSettings();
  });

  renderGoogleButton(body.querySelector("#google-signin-btn"), () => renderSettings());
  body.querySelector("#btn-sync-now")?.addEventListener("click", async () => {
    await syncNow({ announce: true });
    renderSettings();
  });
  body.querySelector("#btn-sign-out")?.addEventListener("click", () => {
    signOut();
    showToast("已登出（這支手機上的資料會保留）");
    renderSettings();
  });

  body.querySelector("#btn-backup-copy")?.addEventListener("click", async () => {
    const json = JSON.stringify(buildBackupPayload(), null, 2);
    try {
      await navigator.clipboard.writeText(json);
      showToast("已複製個人備份 JSON！");
    } catch {
      window.prompt("請長按全選後複製備份資料：", json);
    }
  });
  body.querySelector("#btn-backup-download")?.addEventListener("click", () => {
    const json = JSON.stringify(buildBackupPayload(), null, 2);
    const blob = new Blob([json], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `tw-transit-food-backup-${new Date().toISOString().slice(0, 10)}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast("已下載個人備份檔");
  });
  const fileInput = body.querySelector("#backup-file-input");
  body.querySelector("#btn-backup-file")?.addEventListener("click", () => fileInput?.click());
  fileInput?.addEventListener("change", async () => {
    const file = fileInput.files?.[0];
    if (!file) return;
    try {
      const text = await file.text();
      const n = applyBackupPayload(text);
      showToast(`已還原 ${n} 項個人資料，正在更新畫面...`);
      setTimeout(() => window.location.reload(), 600);
    } catch (err) {
      showToast(err.message);
    }
  });
  body.querySelector("#btn-backup-paste")?.addEventListener("click", () => {
    const text = window.prompt("請貼上先前匯出的台灣通備份 JSON：");
    if (!text) return;
    try {
      const n = applyBackupPayload(text);
      showToast(`已還原 ${n} 項個人資料，正在更新畫面...`);
      setTimeout(() => window.location.reload(), 600);
    } catch (err) {
      showToast(err.message);
    }
  });
}

document.addEventListener("DOMContentLoaded", () => {
  initTheme();
  initBackNavigation({ switchTab });
  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  initMapModule({
    onSwitchTab: switchTab,
    onOpenRoute: (routeKey, goBack) => {
      switchTab("bus");
      openBusRoute(routeKey, goBack);
    },
    onOpenFood: (anchor) => {
      switchTab("food");
      setFoodAnchorAndSearch({ type: "stop", ...anchor });
    },
  });

  initBusModule({
    onLockOnMap: (lock) => {
      switchTab("map");
      lockRouteDirectionOnMap(lock);
    },
    onOpenFood: (anchor) => {
      switchTab("food");
      setFoodAnchorAndSearch({ type: "stop", ...anchor });
    },
  });

  initMrtModule({
    onOpenRoute: (routeKey, goBack) => {
      switchTab("bus");
      openBusRoute(routeKey, goBack);
    },
    onOpenFood: (anchor) => {
      switchTab("food");
      setFoodAnchorAndSearch({ type: "mrt", ...anchor });
    },
  });

  initFoodModule();
  initNewShops({ skipInitialFetch: true });
  initAlertsModule({ skipInitialFetch: true });

  let syncInitialized = false;
  let trackingStarted = false;
  const bootstrapAuthenticated = () => {
    if (!trackingStarted) {
      trackingStarted = true;
      startLocationTracking();
    }
    locateUser(false);
    refreshNewShops();
    refreshAlerts(true);
    if (!syncInitialized) {
      syncInitialized = true;
      initSync();
    }
  };

  (async () => {
    await refreshHealth();
    if (state.pinPending) return;
    if (state.features?.pin_protected) {
      try {
        await apiFetch("/api/mrt/stations?system=TRTC", { allowDuringPinPrompt: true });
        bootstrapAuthenticated();
      } catch (err) {
        if (err?.status === 401 || err?.code === "PIN_LOCKED" || String(err?.code || "").startsWith("PIN")) {
          // 401/429 PIN_* opens PIN modal; bootstrap runs once unlocked.
        } else {
          showToast("暫時無法連線後端，先使用離線與快取功能");
          bootstrapAuthenticated();
        }
      }
    } else {
      bootstrapAuthenticated();
    }
  })();
  window.addEventListener("twtf:synced", () => {
    if (document.getElementById("view-settings")?.classList.contains("active")) renderSettings();
  });

  window.addEventListener("twtf:focus-map", (e) => {
    const { lat, lon } = e.detail || {};
    if (lat != null && lon != null) {
      switchTab("map");
      focusCoordinatesOnMap(lat, lon);
    }
  });

  window.addEventListener("twtf:plan-direct", () => {
    switchTab("bus");
  });

  window.addEventListener("twtf:open-mrt", (e) => {
    const { system, uid } = e.detail || {};
    if (uid) {
      switchTab("mrt");
      openMrtStation(system || "TRTC", uid);
    }
  });

  window.addEventListener("twtf:preview-plan", (e) => {
    if (e.detail) {
      switchTab("map");
      previewPlanOnMap(e.detail);
    }
  });

  // 401 PIN unlock modal & polling stop
  const pinModal = document.getElementById("pin-modal");
  const pinInput = document.getElementById("pin-modal-input");
  const pinErr = document.getElementById("pin-modal-err");
  const pinSubmit = document.getElementById("pin-modal-submit");

  window.addEventListener("twtf:pin-required", (e) => {
    stopBusAutoRefresh();
    stopMrtAutoRefresh();
    const msg =
      e.detail?.code === "PIN_INVALID" || e.detail?.code === "PIN_LOCKED"
        ? e.detail.message || "密碼錯誤"
        : "";
    if (!pinModal.classList.contains("open")) {
      pinInput.value = "";
      pinInput.placeholder = state.pin ? "本機密碼已過期或錯誤，請重新輸入" : "輸入後端設定的 APP_ACCESS_PIN";
      pinErr.textContent = msg;
      pinModal.classList.add("open");
      setTimeout(() => pinInput.focus(), 120);
    } else if (msg) {
      pinErr.textContent = msg;
    }
  });

  const submitPin = async () => {
    const candidate = pinInput.value.trim();
    if (!candidate) {
      pinErr.textContent = "請先輸入存取密碼";
      return;
    }
    pinSubmit.disabled = true;
    pinErr.textContent = "驗證中...";
    state.pin = candidate;
    try {
      await apiFetch("/api/mrt/stations?system=TRTC", { allowDuringPinPrompt: true });
      state.pinPending = false;
      localStorage.setItem("twtf_pin", candidate);
      pinErr.textContent = "";
      pinModal.classList.remove("open");
      showToast("解鎖成功！");
      await refreshHealth();
      bootstrapAuthenticated();
      if (document.getElementById("view-bus")?.classList.contains("active")) resumeBusAutoRefresh();
      if (document.getElementById("view-mrt")?.classList.contains("active")) resumeMrtAutoRefresh();
      if (document.getElementById("view-food")?.classList.contains("active")) searchFood();
    } catch (err) {
      pinErr.textContent = err.message || "PIN 驗證失敗";
    } finally {
      pinSubmit.disabled = false;
    }
  };
  pinSubmit.addEventListener("click", submitPin);
  pinInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") submitPin();
  });

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }
});
