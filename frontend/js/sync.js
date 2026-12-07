/**
 * Google sign-in + syncing personal data across devices.
 *
 * Every synced localStorage key is seen as a set of items (a favourite, a note…). A "shadow"
 * copy remembers what the server already has; the difference between it and localStorage is
 * what changed on this device (new / edited items get the current time, removed ones a deletion
 * mark). The server keeps the newer side of each item and sends back everything, which is then
 * written back to localStorage (lists ordered newest first, trimmed to the app's caps).
 */

import { apiFetch, showToast, state } from "./api.js";

const SESSION_KEY = "twtf_session";
const USER_KEY = "twtf_user";
const SHADOW_KEY = "twtf_sync_shadow";
const LAST_SYNC_KEY = "twtf_last_sync";
const DEBOUNCE_MS = 4000;
const RESUME_MIN_GAP_MS = 60_000;

// What each synced key looks like. Theme and map layer stay per device.
export const SYNC_SPEC = {
  twtf_commutes: { type: "list", id: (x) => x?.id, max: 10 },
  twtf_fav_routes: { type: "list", id: (x) => x?.route_key, max: 12 },
  twtf_fav_stops: { type: "list", id: (x) => x?.pole_id, max: 15 },
  twtf_food_favorites: { type: "list", id: (x) => x?.key, max: 60 },
  twtf_food_eaten: { type: "list", id: (x) => x?.key, max: 120 },
  twtf_my_places: { type: "map" },
  twtf_food_notes: { type: "map", max: 200 },
  twtf_food_hide_extra: { type: "raw" },
};

// ---------- pure helpers (no DOM, no storage) ----------

/** localStorage string -> { id: value }, in list order. */
export function toItems(spec, raw) {
  if (raw == null || raw === "") return {};
  if (spec.type === "raw") return { _: String(raw) };
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return {};
  }
  const out = {};
  if (spec.type === "list") {
    if (!Array.isArray(parsed)) return {};
    for (const item of parsed) {
      const id = spec.id(item);
      if (id != null && id !== "" && !(String(id) in out)) out[String(id)] = item;
    }
  } else if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
    for (const [id, v] of Object.entries(parsed)) if (v != null) out[id] = v;
  }
  return out;
}

/** JSON with object keys sorted, so the same data compares equal whatever the key order. */
function canonical(x) {
  return JSON.stringify(x, (_, v) =>
    v && typeof v === "object" && !Array.isArray(v) ? Object.fromEntries(Object.keys(v).sort().map((k) => [k, v[k]])) : v
  );
}
const same = (a, b) => canonical(a) === canonical(b);

/**
 * What changed on this device since the last sync: { id: { t, v } } (v null = deleted).
 * firstSync: this device has never synced; its items get tiny times so anything newer on the
 * server (edits, deletions from other devices) wins, while items only here are still added.
 */
export function diffItems(current, shadow, now, firstSync = false) {
  const out = {};
  const ids = Object.keys(current);
  ids.forEach((id, idx) => {
    if (shadow && id in shadow && same(shadow[id], current[id])) return;
    // keep list order: earlier in the list = newer
    out[id] = { t: firstSync ? ids.length - idx : now - idx, v: current[id] };
  });
  if (shadow && !firstSync) {
    for (const id of Object.keys(shadow)) if (!(id in current)) out[id] = { t: now, v: null };
  }
  return out;
}

/** Server items { id: {t, v} } -> localStorage string (or null = remove the key). */
export function fromServer(spec, serverItems) {
  const live = Object.entries(serverItems || {}).filter(([, e]) => e && e.v != null);
  if (spec.type === "raw") return live.length ? String(live[0][1].v) : null;
  if (spec.type === "list") {
    const list = live.sort((a, b) => (b[1].t || 0) - (a[1].t || 0)).map(([, e]) => e.v);
    return list.length ? JSON.stringify(spec.max ? list.slice(0, spec.max) : list) : null;
  }
  let entries = live;
  if (spec.max && entries.length > spec.max) {
    entries = entries.sort((a, b) => (b[1].t || 0) - (a[1].t || 0)).slice(0, spec.max);
  }
  return entries.length ? JSON.stringify(Object.fromEntries(entries.map(([id, e]) => [id, e.v]))) : null;
}

// ---------- account ----------

function readJson(key, fallback) {
  try {
    return JSON.parse(localStorage.getItem(key) || "null") ?? fallback;
  } catch {
    return fallback;
  }
}

export function getSession() {
  try {
    return localStorage.getItem(SESSION_KEY) || "";
  } catch {
    return "";
  }
}

export function getSignedInUser() {
  return getSession() ? readJson(USER_KEY, null) || { email: "" } : null;
}

export function lastSyncAt() {
  return Number(localStorage.getItem(LAST_SYNC_KEY)) || 0;
}

let gisPromise = null;
function loadGoogleScript() {
  if (window.google?.accounts?.id) return Promise.resolve();
  if (!gisPromise) {
    gisPromise = new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = "https://accounts.google.com/gsi/client";
      s.async = true;
      s.onload = () => resolve();
      s.onerror = () => {
        gisPromise = null;
        reject(new Error("無法載入 Google 登入（請確認網路）"));
      };
      document.head.appendChild(s);
    });
  }
  return gisPromise;
}

/** Draw the "Sign in with Google" button into el. */
export async function renderGoogleButton(el, onDone) {
  const clientId = state.features?.google_client_id;
  if (!el || !clientId) return;
  try {
    await loadGoogleScript();
  } catch (err) {
    el.textContent = err.message;
    return;
  }
  window.google.accounts.id.initialize({
    client_id: clientId,
    ux_mode: "popup",
    callback: async (resp) => {
      try {
        const res = await apiFetch("/api/auth/google", {
          method: "POST",
          body: JSON.stringify({ credential: resp.credential }),
        });
        localStorage.setItem(SESSION_KEY, res.session);
        localStorage.setItem(USER_KEY, JSON.stringify({ email: res.user.email, name: res.user.name, picture: res.user.picture }));
        localStorage.removeItem(SHADOW_KEY); // first sync for this account on this device
        showToast(`已用 ${res.user.email} 登入，正在同步…`);
        await syncNow({ announce: true });
      } catch (err) {
        showToast(err.message || "登入失敗");
      }
      onDone?.();
    },
  });
  const dark = document.documentElement.dataset.theme === "dark";
  window.google.accounts.id.renderButton(el, {
    theme: dark ? "filled_black" : "outline",
    size: "large",
    text: "signin_with",
    shape: "pill",
    locale: "zh-TW",
  });
}

/** Sign out on this device; the data stays here and on the server. */
export function signOut() {
  [SESSION_KEY, USER_KEY, SHADOW_KEY, LAST_SYNC_KEY].forEach((k) => localStorage.removeItem(k));
  window.google?.accounts?.id?.disableAutoSelect?.();
}

// ---------- syncing ----------

let running = null;
let dirty = false;
let timer = null;
let applying = false;

/** Send this device's changes, write back the merged data. Returns true if anything here changed. */
export async function syncNow({ announce = false } = {}) {
  if (!getSession()) return false;
  if (running) {
    dirty = true;
    return running;
  }
  running = (async () => {
    dirty = false;
    const shadowAll = readJson(SHADOW_KEY, null);
    const firstSync = !shadowAll;
    const now = Date.now();
    const snapshot = {};
    const changes = {};
    for (const [key, spec] of Object.entries(SYNC_SPEC)) {
      snapshot[key] = localStorage.getItem(key);
      const diff = diffItems(toItems(spec, snapshot[key]), shadowAll?.[key] || {}, now, firstSync);
      if (Object.keys(diff).length) changes[key] = diff;
    }
    let res;
    try {
      res = await apiFetch("/api/sync", { method: "POST", body: JSON.stringify({ changes }) });
    } catch (err) {
      if (err?.code === "LOGIN_EXPIRED" || /登入已失效/.test(err?.message || "")) {
        signOut();
        showToast("Google 登入已失效，請到設定頁重新登入");
      }
      return false;
    }
    if (res.email && !readJson(USER_KEY, null)?.email) {
      localStorage.setItem(USER_KEY, JSON.stringify({ ...readJson(USER_KEY, {}), email: res.email }));
    }
    const newShadow = { ...(shadowAll || {}) };
    const changedKeys = [];
    for (const [key, spec] of Object.entries(SYNC_SPEC)) {
      if (localStorage.getItem(key) !== snapshot[key]) {
        dirty = true; // edited while we were waiting: send it next round, don't overwrite it
        continue;
      }
      const next = fromServer(spec, res.data?.[key]);
      if (!same(toItems(spec, next), toItems(spec, snapshot[key]))) {
        applying = true;
        try {
          if (next == null) localStorage.removeItem(key);
          else localStorage.setItem(key, next);
        } finally {
          applying = false;
        }
        changedKeys.push(key);
      }
      newShadow[key] = toItems(spec, localStorage.getItem(key));
    }
    localStorage.setItem(SHADOW_KEY, JSON.stringify(newShadow));
    localStorage.setItem(LAST_SYNC_KEY, String(Date.now()));
    if (changedKeys.length) {
      window.dispatchEvent(new CustomEvent("twtf:synced", { detail: { keys: changedKeys } }));
      if (announce || !firstSync) showToast("已同步其他裝置的收藏與紀錄");
    } else if (announce) {
      showToast("同步完成");
    }
    return changedKeys.length > 0;
  })();
  try {
    return await running;
  } finally {
    running = null;
    if (dirty) scheduleSync();
  }
}

function scheduleSync() {
  if (!getSession()) return;
  clearTimeout(timer);
  timer = setTimeout(() => syncNow(), DEBOUNCE_MS);
}

/** Start syncing: now, when the app comes back to the front, and a few seconds after each change. */
export function initSync() {
  const original = Storage.prototype.setItem;
  const originalRemove = Storage.prototype.removeItem;
  const isSynced = (key) => Object.prototype.hasOwnProperty.call(SYNC_SPEC, key);
  const watch = (key) => {
    if (!applying && isSynced(key)) scheduleSync();
  };
  Storage.prototype.setItem = function (key, value) {
    original.call(this, key, value);
    if (this === window.localStorage) watch(key);
  };
  Storage.prototype.removeItem = function (key) {
    originalRemove.call(this, key);
    if (this === window.localStorage) watch(key);
  };
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && Date.now() - lastSyncAt() > RESUME_MIN_GAP_MS) syncNow();
  });
  if (getSession()) syncNow();
}
