/** Shared API client, storage helpers, navigation URLs, and shared app state */

const PRIMARY_COOLDOWN_MS = 180_000; // 3 minutes before re-probing an offline primary PC
const LAST_NODE_TIMEOUT_MS = 45_000; // last host in the chain: generous, but never hang forever
// Requests that may move to the other host when this host's free-quota share is spent
const QUOTA_FAILOVER_PATHS = ["/api/food/nearby", "/api/food/analyze"];

export function normalizePrimaryApiUrl(raw) {
  const trimmed = String(raw ?? "").trim();
  if (!trimmed) return "";
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error("請輸入完整網址（例如 https://my-pc.tailxxxx.ts.net）");
  }
  const isLocal =
    parsed.protocol === "http:" &&
    (parsed.hostname === "127.0.0.1" || parsed.hostname === "localhost");
  if (parsed.protocol !== "https:" && !isLocal) {
    throw new Error("主機網址必須使用 https://（建議用免費 Tailscale Funnel）");
  }
  return parsed.origin;
}

function loadSavedApiUrl(storageKey) {
  try {
    return normalizePrimaryApiUrl(localStorage.getItem(storageKey) || "");
  } catch {
    return "";
  }
}

export const state = {
  userLat: 25.0378,
  userLon: 121.5072,
  hasRealGps: false,
  features: null,
  selectedStop: null,
  selectedMrt: null,
  routeLock: null, // { routeKey, routeName, goBack, headsign, targetStop, oppositeStop }
  mapLayer: localStorage.getItem("twtf_map_layer") || "nlsc",
  pin: localStorage.getItem("twtf_pin") || "",
  pinPending: false,
  primaryApiUrl: loadSavedApiUrl("twtf_primary_api"),
  secondaryApiUrl: loadSavedApiUrl("twtf_secondary_api"),
  // The other host as told by this site's own backend (/api/health peer_url): used automatically
  // when this site's backend stops answering and no host was set by hand.
  peerApiUrl: loadSavedApiUrl("twtf_peer_api"),
  activeBackend: "same_origin", // "primary" | "secondary" | "fallback" | "same_origin" | "peer"
  primaryDownUntil: 0,
  secondaryDownUntil: 0,
  originDownUntil: 0,
};

/** Remember the other host announced by this site's own backend (only https, never this site). */
export function rememberPeerApiUrl(raw) {
  let normalized = "";
  try {
    normalized = normalizePrimaryApiUrl(raw);
  } catch {
    return;
  }
  if (!normalized.startsWith("https://") || normalized === window.location.origin) return;
  if (normalized === state.peerApiUrl) return;
  state.peerApiUrl = normalized;
  try {
    localStorage.setItem("twtf_peer_api", normalized);
  } catch {
    /* ignore storage error */
  }
}

export function setPrimaryApiUrl(raw) {
  const normalized = normalizePrimaryApiUrl(raw);
  state.primaryApiUrl = normalized;
  state.primaryDownUntil = 0;
  try {
    if (normalized) localStorage.setItem("twtf_primary_api", normalized);
    else localStorage.removeItem("twtf_primary_api");
  } catch {
    /* ignore storage error */
  }
  return normalized;
}

export function setSecondaryApiUrl(raw) {
  const normalized = normalizePrimaryApiUrl(raw);
  state.secondaryApiUrl = normalized;
  state.secondaryDownUntil = 0;
  try {
    if (normalized) localStorage.setItem("twtf_secondary_api", normalized);
    else localStorage.removeItem("twtf_secondary_api");
  } catch {
    /* ignore storage error */
  }
  return normalized;
}

export function resetPrimaryCooldown() {
  state.primaryDownUntil = 0;
  state.secondaryDownUntil = 0;
}

/** 850 -> "850m", 14017 -> "14.0 公里" */
export function formatDistance(m) {
  if (m == null || !Number.isFinite(Number(m))) return "";
  const n = Math.round(Number(m));
  return n >= 1000 ? `${(n / 1000).toFixed(1)} 公里` : `${n}m`;
}

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function showToast(msg, durationMs = 2600) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.remove("show"), durationMs);
}

export function safeHttpUrl(url, fallback = "https://www.google.com/maps") {
  if (!url || typeof url !== "string") return fallback;
  const trimmed = url.trim();
  if (!/^https?:\/\//i.test(trimmed)) return fallback;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return parsed.href;
    }
  } catch {
    // ignore invalid URL
  }
  return fallback;
}

export function safeHexColor(color, fallback = "#0f766e") {
  if (typeof color !== "string") return fallback;
  const trimmed = color.trim();
  return /^#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?$/.test(trimmed) ? trimmed : fallback;
}

export function buildWalkNavUrl(lat, lon, label = "") {
  const dest = `${lat},${lon}`;
  const isApple = /iPhone|iPad|iPod/i.test(navigator.userAgent || "");
  if (isApple) {
    return `https://maps.apple.com/?daddr=${encodeURIComponent(dest)}&dirflg=w`;
  }
  return `https://www.google.com/maps/dir/?api=1&destination=${encodeURIComponent(dest)}&travelmode=walking`;
}

const CLOSED_STATUSES = new Set(["last_passed", "not_operating"]);

/**
 * Render route rows with today's finished routes folded away:
 * open routes first, then "另 N 條今日已收班（點擊展開）".
 * rowHtml(route) builds one row; limit caps the visible open rows (rest go in the fold too).
 */
export function routesWithClosedFold(routes, rowHtml, limit = Infinity) {
  const list = routes || [];
  const open = list.filter((r) => !CLOSED_STATUSES.has(r.eta?.status));
  const closed = list.filter((r) => CLOSED_STATUSES.has(r.eta?.status));
  const shown = open.slice(0, limit);
  const moreOpen = open.slice(limit);
  let html = shown.map(rowHtml).join("");
  if (moreOpen.length) {
    html += `<details class="routes-fold"><summary>另 ${moreOpen.length} 條路線（點擊展開）</summary>${moreOpen.map(rowHtml).join("")}</details>`;
  }
  if (closed.length) {
    html += `<details class="routes-fold is-closed"><summary>另 ${closed.length} 條今日已收班（點擊展開）</summary>${closed.map(rowHtml).join("")}</details>`;
  }
  return html;
}

export function etaPillHtml(eta) {
  const e = eta || { status: "unknown", label: "無資料" };
  return `<span class="eta-pill ${escapeHtml(e.status)}">${escapeHtml(e.label)}</span>`;
}

export function crowdBadgeHtml(bus) {
  if (!bus || !bus.bus_id) return "";
  const lowFloor = bus.low_floor ? "♿ " : "";
  const cr = bus.crowd;
  let crowdHtml = "";
  if (cr) {
    const dots = [1, 2, 3]
      .map((i) => `<span class="crowd-dot ${i <= (cr.filled || 1) ? "on" : ""}"></span>`)
      .join("");
    const remHint = cr.remaining_num > 0 ? `・約${cr.remaining_num}人` : "";
    crowdHtml = `
      <span class="crowd-pill crowd-${escapeHtml(cr.code)}" title="車內擁擠度：${escapeHtml(cr.label)}${remHint}">
        <span class="crowd-meter">${dots}</span>
        <span class="crowd-text-${escapeHtml(cr.code)}">${escapeHtml(cr.label)}</span>
      </span>
    `;
  }
  return `<span class="bus-vehicle-pill">${lowFloor}${escapeHtml(bus.bus_id)}${crowdHtml}</span>`;
}

export function getSavedCommutes() {
  try {
    const raw = JSON.parse(localStorage.getItem("twtf_commutes") || "[]");
    return Array.isArray(raw) ? raw : [];
  } catch {
    return [];
  }
}

export function saveCommutePair(pair) {
  const list = getSavedCommutes();
  const id = `${pair.from.name}->${pair.to.name}`;
  const filtered = list.filter((x) => x.id !== id);
  filtered.unshift({ id, ...pair });
  localStorage.setItem("twtf_commutes", JSON.stringify(filtered.slice(0, 10)));
  showToast(`已儲存常用路線：${pair.from.name} → ${pair.to.name}`);
}

export function removeCommutePair(id) {
  const list = getSavedCommutes().filter((x) => x.id !== id);
  localStorage.setItem("twtf_commutes", JSON.stringify(list));
}

export function getFavoriteRoutes() {
  try {
    const raw = JSON.parse(localStorage.getItem("twtf_fav_routes") || "[]");
    return Array.isArray(raw) ? raw : [];
  } catch {
    return [];
  }
}

export function toggleFavoriteRoute(routeKey, routeName) {
  const list = getFavoriteRoutes();
  const idx = list.findIndex((r) => r.route_key === routeKey);
  if (idx >= 0) {
    list.splice(idx, 1);
    showToast(`已移除常用路線 ${routeName}`);
  } else {
    list.unshift({ route_key: routeKey, name: routeName });
    showToast(`已收藏常用路線 ${routeName}`);
  }
  localStorage.setItem("twtf_fav_routes", JSON.stringify(list.slice(0, 12)));
  return idx < 0;
}

export function getFavoriteStops() {
  try {
    const raw = JSON.parse(localStorage.getItem("twtf_fav_stops") || "[]");
    return Array.isArray(raw) ? raw : [];
  } catch {
    return [];
  }
}

export function toggleFavoriteStop(stop) {
  const list = getFavoriteStops();
  const idx = list.findIndex((s) => s.pole_id === stop.pole_id);
  if (idx >= 0) {
    list.splice(idx, 1);
    showToast(`已移除收藏站牌 ${stop.name}`);
  } else {
    list.unshift({
      pole_id: stop.pole_id,
      name: stop.name,
      address: stop.address || "",
      compass: stop.compass,
      lat: stop.lat,
      lon: stop.lon,
    });
    showToast(`已收藏站牌 ${stop.name}`);
  }
  localStorage.setItem("twtf_fav_stops", JSON.stringify(list.slice(0, 15)));
  return idx < 0;
}

async function fetchWithTimeout(url, options, timeoutMs) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    return await fetch(url, { ...options, signal: ctrl.signal });
  } finally {
    clearTimeout(timer);
  }
}

export async function apiFetch(path, options = {}) {
  if (state.pinPending && !options.allowDuringPinPrompt && path !== "/api/health") {
    throw new Error("請先輸入個人存取密碼");
  }
  const headers = new Headers(options.headers || {});
  if (state.pin) {
    headers.set("X-App-Pin", state.pin);
  }
  const session = path === "/api/sync" ? localStorage.getItem("twtf_session") : "";
  if (session) {
    headers.set("X-User-Session", session);
  }
  if (options.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const now = Date.now();
  const origin = window.location.origin;
  const hasCustomNodes = Boolean(state.primaryApiUrl || state.secondaryApiUrl);

  // Build ordered failover chain: 1. Home PC -> 2. Backup PC -> 3. Current site / Cloud Run
  const chain = [];
  const seenBases = new Set();
  if (state.primaryApiUrl) {
    seenBases.add(state.primaryApiUrl);
    if (now >= state.primaryDownUntil) {
      chain.push({ slot: "primary", base: state.primaryApiUrl, downProp: "primaryDownUntil" });
    }
  }
  if (state.secondaryApiUrl && !seenBases.has(state.secondaryApiUrl)) {
    seenBases.add(state.secondaryApiUrl);
    if (now >= state.secondaryDownUntil) {
      chain.push({ slot: "secondary", base: state.secondaryApiUrl, downProp: "secondaryDownUntil" });
    }
  }
  const peer = state.peerApiUrl;
  if (!hasCustomNodes && peer && peer !== origin) {
    // No host set by hand: this site first, then the other host it told us about
    if (now >= state.originDownUntil) {
      chain.push({ slot: "same_origin", base: origin, downProp: "originDownUntil" });
    }
    chain.push({ slot: "peer", base: peer, downProp: null });
  } else if (!seenBases.has(origin)) {
    chain.push({ slot: hasCustomNodes ? "fallback" : "same_origin", base: origin, downProp: null });
  } else if (!chain.length) {
    // All configured nodes are in cooldown and current origin was one of them: retry current origin
    const selfSlot = origin === state.primaryApiUrl ? "primary" : "secondary";
    chain.push({ slot: selfSlot, base: origin, downProp: null });
  }

  const isSlowFoodOp =
    path.startsWith("/api/food/analyze") ||
    path.startsWith("/api/food/nearby") ||
    path.startsWith("/api/food/enrich") ||
    path.startsWith("/api/food/new-shops") ||
    path.startsWith("/api/food/watch-areas");
  const timeoutMs = isSlowFoodOp ? 28000 : 6500;

  let resp = null;
  let data = null;
  let usedIndex = -1;

  for (let i = 0; i < chain.length; i++) {
    const node = chain[i];
    const isLast = i === chain.length - 1;
    const url = node.base === origin ? path : `${node.base}${path}`;
    try {
      const candidate = isLast
        ? await fetchWithTimeout(url, { ...options, headers }, LAST_NODE_TIMEOUT_MS)
        : await fetchWithTimeout(url, { ...options, headers }, timeoutMs);
      const parsed = await candidate.json().catch(() => null);
      // Every API answer is JSON: a non-JSON error page (gateway, hosting 404) means the backend is gone
      const isGatewayDown =
        !isLast &&
        (candidate.status === 502 ||
          candidate.status === 504 ||
          (candidate.status === 503 && (!parsed || typeof parsed.ok !== "boolean")) ||
          (!parsed && candidate.status >= 400));
      if (!isGatewayDown) {
        resp = candidate;
        data = parsed || { ok: false, error: `HTTP ${candidate.status}` };
        state.activeBackend = node.slot;
        usedIndex = i;
        break;
      }
    } catch (err) {
      if (isLast) {
        if (err?.name === "AbortError") throw new Error("伺服器回應逾時，請稍後再試");
        throw err;
      }
    }
    if (node.downProp) {
      state[node.downProp] = Date.now() + PRIMARY_COOLDOWN_MS;
    }
  }

  // This host's share of the free quota is spent (but the shared total is not): let the other
  // host answer this one request from its own share. Bus/MRT requests never do this.
  if (data?.quota_exhausted_here && QUOTA_FAILOVER_PATHS.some((p) => path.startsWith(p))) {
    const usedBase = chain[usedIndex]?.base;
    const others = chain.slice(usedIndex + 1).map((n) => n.base);
    const peer = state.features?.peer_url;
    if (peer && /^https:\/\//.test(peer) && peer !== usedBase) others.push(peer);
    let answered = false;
    for (const base of [...new Set(others)].filter((b) => b !== usedBase)) {
      try {
        const url = base === origin ? path : `${base}${path}`;
        const candidate = await fetchWithTimeout(url, { ...options, headers }, isSlowFoodOp ? 28000 : 8000);
        const parsed = await candidate.json().catch(() => null);
        if (candidate.ok && parsed?.ok !== false && !parsed?.quota_exhausted_here) {
          showToast("這台主機的免費額度已用完，這次改由另一台主機查詢");
          resp = candidate;
          data = parsed;
          answered = true;
          break;
        }
      } catch {
        /* other host unreachable: keep this host's free fallback answer */
      }
    }
    // The analysis waited for the other host (to avoid paying for Google details twice);
    // nobody could run the AI, so ask this host again for the Google part alone.
    if (!answered && data?.deferred && typeof options.body === "string") {
      try {
        const body = JSON.stringify({ ...JSON.parse(options.body), defer_if_quota: false });
        const url = usedBase === origin ? path : `${usedBase}${path}`;
        const again = await fetchWithTimeout(url, { ...options, body, headers }, 28000);
        const parsed = await again.json().catch(() => null);
        if (again.ok && parsed) {
          resp = again;
          data = parsed;
        }
      } catch {
        /* keep the deferred answer; the page shows what it has */
      }
    }
  }

  // 401 PIN_* or explicit 429 PIN_LOCKED opens the PIN box; generic 429 rate-limits & LOGIN_EXPIRED do not
  if (
    (resp.status === 401 && String(data.code || "PIN_REQUIRED").startsWith("PIN")) ||
    (resp.status === 429 && data.code === "PIN_LOCKED")
  ) {
    state.pinPending = true;
    window.dispatchEvent(
      new CustomEvent("twtf:pin-required", {
        detail: { message: data.error || "請輸入個人存取密碼", code: data.code || "PIN_REQUIRED" },
      })
    );
  } else if (resp.ok && path !== "/api/health") {
    state.pinPending = false;
  }
  if (!resp.ok || data.ok === false) {
    const err = new Error(data.error || `請求失敗 (${resp.status})`);
    if (data.code) err.code = data.code;
    err.status = resp.status;
    throw err;
  }
  return data;
}
