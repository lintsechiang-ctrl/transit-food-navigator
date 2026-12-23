/** Exact-Bus-Plate Alighting Reminder & Destination Boarding Reminder (Web Push + Live Bar) */

import { apiFetch, escapeHtml, showToast, state } from "./api.js";

const CLIENT_ID_KEY = "twtf_client_id";
const BG_SOUND_KEY = "twtf_alert_bg_sound"; // "0" = off (this device only)
const PUSH_CONFIRM_MS = 15000;
let pollTimer = null;
let wakeLockSentinel = null;
let alarmLoopTimer = null;
let alarmAutoStopTimer = null;
let alarmAudioCtx = null;
const seenEventIds = new Set();
const gpsPreFired = new Set();
const gpsArrFired = new Set();
const ackedAlertUntil = new Map();
let currentAlerts = [];
// A page that plays (inaudible) audio is not frozen when minimised, so it can keep polling and ring
let keepAliveEl = null;
let alarmEl = null;
const pushConfirmed = new Set();
const pushWaiting = new Map(); // alert id -> when we started waiting for the test push

/** Unlock Web Audio inside a direct user tap so iOS Safari / Android Chrome won't block later alarms. */
function unlockAlertAudio() {
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    if (!alarmAudioCtx || alarmAudioCtx.state === "closed") {
      alarmAudioCtx = new AudioCtx();
    }
    if (alarmAudioCtx.state === "suspended") {
      alarmAudioCtx.resume().catch(() => {});
    }
    const buf = alarmAudioCtx.createBuffer(1, 1, 22050);
    const src = alarmAudioCtx.createBufferSource();
    src.buffer = buf;
    src.connect(alarmAudioCtx.destination);
    src.start(0);
  } catch {
    /* ignore */
  }
  startBackgroundSound();
}

function backgroundSoundWanted() {
  try {
    return localStorage.getItem(BG_SOUND_KEY) !== "0";
  } catch {
    return true;
  }
}

const backgroundSoundOn = () => Boolean(keepAliveEl && !keepAliveEl.paused);

/** Must run inside a tap: browsers only let audio start (and later alarms ring) from a user gesture. */
function startBackgroundSound() {
  if (!backgroundSoundWanted()) return;
  try {
    if (!keepAliveEl) {
      keepAliveEl = new Audio("/audio/keepalive.wav");
      keepAliveEl.loop = true;
      keepAliveEl.addEventListener("pause", renderAlertBar);
      keepAliveEl.addEventListener("playing", renderAlertBar);
      alarmEl = new Audio("/audio/alarm.wav");
      alarmEl.preload = "auto";
      alarmEl.muted = true;
      alarmEl
        .play()
        .then(() => {
          alarmEl.pause();
          alarmEl.currentTime = 0;
        })
        .catch(() => {})
        .finally(() => {
          alarmEl.muted = false;
        });
    }
    keepAliveEl.play().catch(() => {});
    if ("mediaSession" in navigator && "MediaMetadata" in window) {
      navigator.mediaSession.metadata = new MediaMetadata({ title: "公車提醒進行中", artist: "台灣通" });
    }
  } catch {
    /* no audio support: system notifications still work */
  }
}

/** Alarm dismissed: once nothing is being monitored, give the audio back to other apps. */
function endAlarm() {
  stopUrgentAlarm();
  if (!currentAlerts.some((a) => !a.completed)) stopBackgroundSound();
}

function stopBackgroundSound() {
  if (backgroundSoundOn()) keepAliveEl.pause();
  if ("mediaSession" in navigator) navigator.mediaSession.metadata = null;
}

/** Media-element alarm: unlike Web Audio it still rings while the page is minimised. */
function ringInBackground() {
  if (!alarmEl || !document.hidden) return false;
  try {
    alarmEl.currentTime = 0;
    alarmEl.play().catch(() => {});
    return true;
  } catch {
    return false;
  }
}

/** Tell the server to stop repeating the push for this alert. */
function acknowledgeAlert(alertId) {
  const a = currentAlerts.find((x) => x.id === alertId);
  if (!a?.ack_token) return;
  apiFetch("/api/alerts/ack", {
    method: "POST",
    body: JSON.stringify({ alert_id: a.id, ack_token: a.ack_token }),
  }).catch(() => {});
}

function backgroundSoundOptionHtml() {
  return `
    <label class="meta-line" style="margin:0;display:flex;gap:8px;align-items:flex-start;font-size:12.5px;">
      <input type="checkbox" class="js-bg-sound" ${backgroundSoundWanted() ? "checked" : ""} />
      <span><strong>縮小後也大聲響鈴</strong>（建議開啟）。提醒期間會佔用播放功能，可能暫停你正在聽的音樂。</span>
    </label>
  `;
}

function bindBackgroundSoundOption(root) {
  root.querySelector(".js-bg-sound")?.addEventListener("change", (e) => {
    try {
      localStorage.setItem(BG_SOUND_KEY, e.target.checked ? "1" : "0");
    } catch {
      /* private mode: applies to this visit only */
    }
    if (!e.target.checked) stopBackgroundSound();
  });
}

/** One line under an alert: can it really reach the user while minimised? */
function deliveryStatusHtml(a) {
  if (a.completed) return "";
  const lines = [];
  if (a.push_state === "none" || a.push_state === "gone") {
    lines.push("⚠️ 這支裝置收不到系統通知，請讓台灣通保持開著");
  } else if (a.push_state === "failed") {
    lines.push("⚠️ 通知送出失敗，請讓台灣通保持開著");
  } else if (pushConfirmed.has(a.id)) {
    lines.push("✅ 已收到測試通知；沒聽到聲音請檢查手機的通知音效與勿擾模式");
  } else if (pushWaiting.has(a.id) && Date.now() - pushWaiting.get(a.id) > PUSH_CONFIRM_MS) {
    lines.push("⚠️ 還沒收到測試通知，請讓台灣通保持開著，並檢查手機的通知設定");
  }
  if (backgroundSoundWanted() && !backgroundSoundOn()) {
    lines.push(`<button class="btn btn-soft btn-sm js-start-bg-sound" type="button">🔊 開啟縮小響鈴</button>`);
  }
  return lines.map((l) => `<span class="alert-bar-note">${l}</span>`).join("");
}

function haversineMeters(lat1, lon1, lat2, lon2) {
  const toRad = (d) => (d * Math.PI) / 180;
  const dLat = toRad(lat2 - lat1);
  const dLon = toRad(lon2 - lon1);
  const a =
    Math.sin(dLat / 2) ** 2 +
    Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) ** 2;
  return 6371000 * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}

function getClientId() {
  try {
    let cid = localStorage.getItem(CLIENT_ID_KEY);
    if (!cid) {
      cid = "c_" + Math.random().toString(36).slice(2, 12) + Date.now().toString(36).slice(-4);
      localStorage.setItem(CLIENT_ID_KEY, cid);
    }
    return cid;
  } catch {
    return "c_fallback";
  }
}

/** Why this device may not get a system notification, shown before an alert is set. */
function deliveryHintHtml() {
  if ("Notification" in window && Notification.permission === "denied") {
    return `
    <div class="status-banner warning" style="font-size:12.5px;" role="alert">
      🔕 <strong>通知被封鎖了</strong>：鎖屏或切到別的 App 時收不到系統通知，請盡量把台灣通開在畫面上。請到瀏覽器的「網站設定 → 通知」改成允許。
    </div>
  `;
  }
  return iosSafariNonPwaHintHtml();
}

/** Appended to the "alert is on" toast when this device has no push subscription. */
const pushOffNote = (subscription) => (subscription ? "" : "。目前無法發送系統通知，請讓台灣通保持開在畫面上");

function iosSafariNonPwaHintHtml() {
  const isIos = /iPhone|iPad|iPod/i.test(navigator.userAgent || "");
  if (!isIos) return "";
  const isStandalone =
    Boolean(window.navigator.standalone) ||
    Boolean(window.matchMedia && window.matchMedia("(display-mode: standalone)").matches);
  if (isStandalone) return "";
  return `
    <div class="status-banner warning" style="font-size:12.5px;">
      📱 <strong>iPhone 提醒</strong>：目前在 Safari 分頁開啟，鎖屏時無法收到系統推播；點下方「分享 → 加入主畫面」並從桌面圖示開啟即可啟用背景推播（分頁開啟期間仍會震動與語音提醒）。
    </div>
  `;
}

function urlBase64ToUint8Array(base64String) {
  const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
  const rawData = window.atob(base64);
  const out = new Uint8Array(rawData.length);
  for (let i = 0; i < rawData.length; i++) {
    out[i] = rawData.charCodeAt(i);
  }
  return out;
}

async function ensurePushSubscription() {
  if (!("Notification" in window) || !("serviceWorker" in navigator)) {
    return null;
  }
  try {
    let perm = Notification.permission;
    if (perm === "default") {
      perm = await Notification.requestPermission();
    }
    if (perm !== "granted") {
      return null;
    }
    const reg = await navigator.serviceWorker.ready;
    if (!reg.pushManager) return null;

    let sub = await reg.pushManager.getSubscription();
    if (!sub) {
      const keyRes = await apiFetch("/api/alerts/vapid-public-key");
      if (!keyRes.public_key) return null;
      sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(keyRes.public_key),
      });
    }
    return sub ? sub.toJSON() : null;
  } catch {
    return null;
  }
}

async function syncWakeLock(hasActive) {
  if (!("wakeLock" in navigator)) return;
  try {
    if (hasActive && !wakeLockSentinel && !document.hidden) {
      wakeLockSentinel = await navigator.wakeLock.request("screen");
      wakeLockSentinel.addEventListener("release", () => {
        wakeLockSentinel = null;
      });
    } else if (!hasActive && wakeLockSentinel) {
      await wakeLockSentinel.release();
      wakeLockSentinel = null;
    }
  } catch {
    /* ignore wakeLock restriction */
  }
}

function stopUrgentAlarm() {
  if (alarmLoopTimer) {
    clearInterval(alarmLoopTimer);
    alarmLoopTimer = null;
  }
  if (alarmAutoStopTimer) {
    clearTimeout(alarmAutoStopTimer);
    alarmAutoStopTimer = null;
  }
  try {
    if (navigator.vibrate) navigator.vibrate(0);
  } catch {
    /* ignore */
  }
  try {
    if ("speechSynthesis" in window) window.speechSynthesis.cancel();
  } catch {
    /* ignore */
  }
  document.getElementById("twtf-urgent-alarm")?.remove();
}

function playAlertChimeAndSpeak(title, body, loud = true) {
  try {
    if (navigator.vibrate) {
      navigator.vibrate(loud ? [500, 150, 500, 150, 700, 150, 500] : [320, 120, 320]);
    }
  } catch {
    /* ignore */
  }
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (AudioCtx) {
      if (!alarmAudioCtx || alarmAudioCtx.state === "closed") {
        alarmAudioCtx = new AudioCtx();
      }
      if (alarmAudioCtx.state === "suspended") {
        alarmAudioCtx.resume().catch(() => {});
      }
      const ctx = alarmAudioCtx;
      if (ringInBackground()) return speakAlert(title, body);
      const notes = loud ? [988, 1318, 988, 1568] : [880, 1174, 1318];
      const peakGain = loud ? 0.55 : 0.25;
      notes.forEach((freq, idx) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = loud ? "sawtooth" : "triangle";
        osc.frequency.value = freq;
        const start = ctx.currentTime + idx * 0.16;
        gain.gain.setValueAtTime(peakGain, start);
        gain.gain.exponentialRampToValueAtTime(0.001, start + 0.15);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(start);
        osc.stop(start + 0.16);
      });
    }
  } catch {
    /* ignore audio restriction */
  }
  speakAlert(title, body);
}

function speakAlert(title, body) {
  try {
    if ("speechSynthesis" in window) {
      window.speechSynthesis.cancel();
      const utter = new SpeechSynthesisUtterance(`${title}。${body}`);
      utter.lang = "zh-TW";
      utter.rate = 1.05;
      utter.volume = 1.0;
      window.speechSynthesis.speak(utter);
    }
  } catch {
    /* ignore speech restriction */
  }
}

function showUrgentAlarmOverlay(evt, alertId = "") {
  stopUrgentAlarm();
  const el = document.createElement("div");
  el.id = "twtf-urgent-alarm";
  el.className = "urgent-alarm-overlay";
  el.setAttribute("role", "alertdialog");
  el.setAttribute("aria-modal", "true");
  el.innerHTML = `
    <div class="urgent-alarm-card">
      <div class="urgent-alarm-badge">🚨 即時公車提醒</div>
      <div class="urgent-alarm-title">${escapeHtml(evt.title)}</div>
      <div class="urgent-alarm-body">${escapeHtml(evt.body)}</div>
      <div class="urgent-alarm-actions">
        <button id="btn-alarm-ack" class="btn btn-primary urgent-alarm-ack" type="button">✅ 我知道了，停止提醒</button>
        ${
          alertId
            ? `<button id="btn-alarm-cancel" class="btn btn-soft" type="button" style="width:100%;">🔕 停止並結束此監控</button>`
            : ""
        }
      </div>
    </div>
  `;
  document.body.appendChild(el);
  el.querySelector("#btn-alarm-ack")?.addEventListener("click", () => {
    if (alertId) {
      ackedAlertUntil.set(alertId, Date.now() + 30000);
      acknowledgeAlert(alertId);
    }
    endAlarm();
  });
  el.querySelector("#btn-alarm-cancel")?.addEventListener("click", () => {
    if (alertId) ackedAlertUntil.set(alertId, Date.now() + 60000);
    stopUrgentAlarm();
    if (alertId) cancelAlert(alertId);
  });

  // Repeat loud chime + vibration every 2.8s in noisy environments until acknowledged (max 45s)
  let pulseCount = 0;
  playAlertChimeAndSpeak(evt.title, evt.body, true);
  alarmLoopTimer = setInterval(() => {
    pulseCount += 1;
    // Speak again every 2nd pulse so speech isn't cut off mid-sentence
    if (pulseCount % 2 === 0) {
      playAlertChimeAndSpeak(evt.title, evt.body, true);
    } else {
      try {
        if (navigator.vibrate) navigator.vibrate([500, 150, 500, 150, 700]);
      } catch {
        /* ignore */
      }
      if (ringInBackground()) return;
      try {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (AudioCtx && alarmAudioCtx && alarmAudioCtx.state === "running") {
          [988, 1318, 1568].forEach((freq, idx) => {
            const osc = alarmAudioCtx.createOscillator();
            const gain = alarmAudioCtx.createGain();
            osc.type = "sawtooth";
            osc.frequency.value = freq;
            const start = alarmAudioCtx.currentTime + idx * 0.14;
            gain.gain.setValueAtTime(0.55, start);
            gain.gain.exponentialRampToValueAtTime(0.001, start + 0.13);
            osc.connect(gain);
            gain.connect(alarmAudioCtx.destination);
            osc.start(start);
            osc.stop(start + 0.14);
          });
        }
      } catch {
        /* ignore */
      }
    }
  }, 2800);
  alarmAutoStopTimer = setTimeout(endAlarm, 45000);
}

function fireClientEvent(evt, alertId = "") {
  // Acknowledging "3 stops left" must not silence "get off now" a few seconds later
  const isFinalCall = Boolean(currentAlerts.find((x) => x.id === alertId)?.completed) && !gpsArrFired.has(alertId);
  const suppressedUntil = alertId && !isFinalCall ? ackedAlertUntil.get(alertId) || 0 : 0;
  if (evt.urgent && Date.now() >= suppressedUntil) {
    showUrgentAlarmOverlay(evt, alertId);
  } else {
    if (Date.now() >= suppressedUntil) playAlertChimeAndSpeak(evt.title, evt.body, false);
    showToast(`${evt.title}｜${evt.body}`, 8000);
  }
  if ("Notification" in window && Notification.permission === "granted" && "serviceWorker" in navigator) {
    const ackToken = currentAlerts.find((x) => x.id === alertId)?.ack_token || "";
    navigator.serviceWorker.ready
      .then((reg) =>
        reg.showNotification(evt.title, {
          body: evt.body,
          icon: "/icon.svg",
          badge: "/icon.svg",
          tag: evt.tag || evt.id,
          renotify: true,
          requireInteraction: Boolean(evt.urgent),
          silent: false,
          data: { alertId, ackToken },
          vibrate: [500, 150, 500, 150, 700, 200, 500],
        })
      )
      .catch(() => {});
  }
}

/** Real-time phone GPS assist for alighting alerts (zero server/feed latency). */
function checkGpsAlightProximity() {
  if (state.gpsStatus !== "ok" || state.userLat == null || state.userLon == null) return;
  for (const a of currentAlerts) {
    if (a.kind !== "alight" || a.completed) continue;
    if (a.dest_lat == null || a.dest_lon == null) continue;
    const d = Math.round(haversineMeters(state.userLat, state.userLon, a.dest_lat, a.dest_lon));
    if (d <= 450 && !gpsArrFired.has(a.id)) {
      gpsArrFired.add(a.id);
      gpsPreFired.add(a.id);
      fireClientEvent(
        {
          id: `gps-arr-${a.id}`,
          title: `🚨 即將抵達「${a.dest_stop_name}」！準備下車`,
          body: `手機 GPS 顯示距下車站僅約 ${d} 公尺（${a.route_name}），請立刻按下車鈴！`,
          tag: `gps-arr-${a.id}`,
          urgent: true,
        },
        a.id
      );
    } else if (d <= 900 && !gpsPreFired.has(a.id)) {
      gpsPreFired.add(a.id);
      fireClientEvent(
        {
          id: `gps-pre-${a.id}`,
          title: `🔔 快到「${a.dest_stop_name}」囉！`,
          body: `手機 GPS 顯示距下車站約 ${d} 公尺（${a.route_name}），請準備收拾物品。`,
          tag: `gps-pre-${a.id}`,
          urgent: true,
        },
        a.id
      );
    }
  }
}

function renderAlertBar() {
  const bar = document.getElementById("active-alert-bar");
  if (!bar) return;
  if (!currentAlerts.length) {
    bar.style.display = "none";
    bar.innerHTML = "";
    return;
  }

  bar.style.display = "flex";
  bar.innerHTML = currentAlerts
    .map((a) => {
      const topCand = (a.candidates || [])[0];
      const canSwitchToAlight = a.kind === "board" && topCand && topCand.bus_id;
      const icon = a.kind === "alight" ? "🎯" : a.kind === "board_stop" ? "🚌" : "🏠";
      const label =
        a.kind === "alight"
          ? "車號＋GPS 下車監控"
          : a.kind === "board_stop"
          ? "指定站牌上車監控"
          : "到站上車監控";
      return `
        <div class="alert-bar-item ${a.completed ? "is-done" : ""}">
          <div class="alert-bar-text">
            <strong>${icon} ${label}</strong>
            <span>${escapeHtml(a.status_text)}</span>
            ${deliveryStatusHtml(a)}
          </div>
          <div class="alert-bar-actions">
            ${
              canSwitchToAlight
                ? `<button class="btn btn-primary btn-sm js-board-to-alight" data-aid="${escapeHtml(a.id)}" type="button">🎯 已上 ${escapeHtml(topCand.bus_id)} ➔ 下車提醒</button>`
                : ""
            }
            <button class="btn btn-soft btn-sm js-cancel-alert" data-aid="${escapeHtml(a.id)}" type="button">✕ 關閉</button>
          </div>
        </div>
      `;
    })
    .join("");

  bar.querySelectorAll(".js-start-bg-sound").forEach((btn) => {
    btn.addEventListener("click", unlockAlertAudio);
  });

  bar.querySelectorAll(".js-cancel-alert").forEach((btn) => {
    btn.addEventListener("click", () => cancelAlert(btn.dataset.aid));
  });

  bar.querySelectorAll(".js-board-to-alight").forEach((btn) => {
    btn.addEventListener("click", async () => {
      unlockAlertAudio();
      const boardAlert = currentAlerts.find((x) => x.id === btn.dataset.aid);
      const cand = boardAlert?.candidates?.[0];
      if (!cand) return;
      await cancelAlert(boardAlert.id, true);
      await createAlightAlertDirect({
        routeKey: cand.route_key,
        routeName: cand.route_name,
        busId: cand.bus_id,
        destGoBack: cand.dest_go_back,
        destStopName: cand.dest_stop_name,
        destPos: cand.dest_pos,
        destLat: cand.dest_lat,
        destLon: cand.dest_lon,
        leadStops: 3,
      });
    });
  });
}

export async function refreshAlerts(isInitial = false) {
  try {
    const res = await apiFetch(`/api/alerts?client_id=${encodeURIComponent(getClientId())}`);
    const list = res.alerts || [];
    currentAlerts = list; // before firing events, which look up the alert's ack token
    for (const a of list) {
      if (!a.completed && a.push_state !== "none" && !isInitial && !pushWaiting.has(a.id)) {
        pushWaiting.set(a.id, Date.now());
      }
      for (const evt of a.events || []) {
        if (!seenEventIds.has(evt.id)) {
          seenEventIds.add(evt.id);
          if (!isInitial) {
            fireClientEvent(evt, a.id);
          }
        }
      }
    }
    renderAlertBar();
    checkGpsAlightProximity();
    const hasRunning = list.some((a) => !a.completed);
    syncWakeLock(hasRunning);
    if (!hasRunning && !alarmLoopTimer) stopBackgroundSound();
    if (hasRunning && !pollTimer) {
      // Also while hidden: the alarm has to ring when the app is minimised
      pollTimer = setInterval(() => refreshAlerts(false), 6000);
    } else if (!hasRunning && pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  } catch {
    /* ignore transient offline error */
  }
}

export async function cancelAlert(alertId, silent = false) {
  try {
    await apiFetch(`/api/alerts/${encodeURIComponent(alertId)}?client_id=${encodeURIComponent(getClientId())}`, {
      method: "DELETE",
    });
  } catch {
    /* already removed */
  }
  currentAlerts = currentAlerts.filter((a) => a.id !== alertId);
  renderAlertBar();
  if (!silent) showToast("已關閉提醒監控");
  if (!currentAlerts.some((a) => !a.completed) && pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
    syncWakeLock(false);
    stopBackgroundSound();
  }
}

async function createAlightAlertDirect({
  routeKey,
  routeName,
  busId,
  destGoBack,
  destStopName,
  destPos,
  destLat,
  destLon,
  leadStops = 3,
}) {
  const subscription = await ensurePushSubscription();
  const res = await apiFetch("/api/alerts/alight", {
    method: "POST",
    body: JSON.stringify({
      client_id: getClientId(),
      route_key: routeKey,
      route_name: routeName,
      bus_id: busId,
      dest_go_back: destGoBack,
      dest_stop_name: destStopName,
      dest_pos: destPos,
      dest_lat: destLat,
      dest_lon: destLon,
      lead_stops: leadStops,
      subscription,
    }),
  });
  for (const evt of res.alert?.events || []) {
    seenEventIds.add(evt.id);
  }
  showToast(`🎯 已鎖定 ${routeName} 車號 ${busId}！將於「${destStopName}」前 ${leadStops} 站提醒下車${pushOffNote(subscription)}`, subscription ? 2600 : 6000);
  await refreshAlerts(false);
}

export async function openAlightModal({
  routeKey,
  routeName,
  destGoBack = "0",
  destStopName,
  destPos = null,
  destLat = null,
  destLon = null,
  prefillBusId = "",
}) {
  const modal = document.getElementById("alert-modal");
  const titleEl = document.getElementById("alert-modal-title");
  const subEl = document.getElementById("alert-modal-sub");
  const bodyEl = document.getElementById("alert-modal-body");

  titleEl.textContent = `🎯 下車提醒：${routeName} ➔ ${destStopName}`;
  subEl.textContent = "鎖定您搭乘的「專屬車牌號碼」，快到下車站時自動震動、語音與推播通知";
  bodyEl.innerHTML = `<div class="meta-line" style="margin-bottom:6px;">🚌 正在查詢路線即時行駛車號…</div><div class="skeleton"></div>`;
  modal.classList.add("open");

  let vehicles = [];
  try {
    const vRes = await apiFetch(`/api/bus/vehicles?route_key=${encodeURIComponent(routeKey)}`);
    vehicles = vRes.vehicles || [];
  } catch {
    vehicles = [];
  }

  // Put same-direction vehicles first
  vehicles.sort((a, b) => (a.go_back === String(destGoBack) ? -1 : 1) - (b.go_back === String(destGoBack) ? -1 : 1));
  const chosenPlate = prefillBusId || vehicles[0]?.bus_id || "";
  let leadStops = 3;

  const chipsHtml = vehicles.length
    ? vehicles
        .map(
          (v) => `
        <button class="chip js-pick-plate ${v.bus_id === chosenPlate ? "active" : ""}" data-plate="${escapeHtml(v.bus_id)}" type="button">
          ${v.low_floor ? "♿ " : "🚌 "}<strong>${escapeHtml(v.bus_id)}</strong>
          ${v.nearest_name ? `・近 ${escapeHtml(v.nearest_name)}` : ""}
        </button>`
        )
        .join("")
    : `<div class="meta-line">目前路線上暫無回傳即時車號，可直接輸入車廂內的車牌號碼（如 KKA-0955）</div>`;

  bodyEl.innerHTML = `
    <div>
      <div style="font-weight:700;margin-bottom:6px;">1. 選擇或輸入您正在搭的「車牌號碼」</div>
      <div class="chips-row" style="flex-wrap:wrap;overflow:visible;">${chipsHtml}</div>
      <div class="search-box" style="margin-top:8px;">
        <span>🔢</span>
        <input id="alight-plate-input" type="text" value="${escapeHtml(chosenPlate)}" placeholder="例如 KKA-0955 或 409-FY" />
      </div>
    </div>

    <div>
      <div style="font-weight:700;margin-bottom:6px;">2. 提前幾站通知準備下車？</div>
      <div id="alight-lead-chips" class="chips-row">
        <button class="chip" data-lead="2" type="button">提前 2 站</button>
        <button class="chip active" data-lead="3" type="button">提前 3 站（推薦）</button>
        <button class="chip" data-lead="4" type="button">提前 4 站</button>
      </div>
    </div>

    ${deliveryHintHtml()}
    ${backgroundSoundOptionHtml()}

    <div class="meta-line" style="margin:0;font-size:12px;">
      💡 快到、剩 1 站、即將進站各提醒一次；沒按「我知道了」會再通知 2 次。公車定位會慢幾十秒，仍請留意站名。
    </div>

    <div style="display:flex;gap:8px;flex-wrap:wrap;">
      <button id="btn-confirm-alight" class="btn btn-primary" style="flex:1;" type="button">🔔 鎖定這台車號・開啟下車提醒</button>
      <button class="btn btn-soft js-test-alarm" type="button">🔊 測試響鈴</button>
    </div>
  `;

  bindBackgroundSoundOption(bodyEl);
  bodyEl.querySelector(".js-test-alarm")?.addEventListener("click", () => {
    playAlertChimeAndSpeak("測試提醒", "這是公車提醒的鈴聲、震動與語音播報測試，確認音量足夠大聲！");
    showToast("🔊 已播放測試警報音、震動與語音");
  });

  const plateInput = bodyEl.querySelector("#alight-plate-input");
  bodyEl.querySelectorAll(".js-pick-plate").forEach((btn) => {
    btn.addEventListener("click", () => {
      plateInput.value = btn.dataset.plate;
      bodyEl.querySelectorAll(".js-pick-plate").forEach((b) => b.classList.toggle("active", b === btn));
    });
  });

  bodyEl.querySelectorAll("#alight-lead-chips .chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      leadStops = Number(btn.dataset.lead) || 3;
      bodyEl.querySelectorAll("#alight-lead-chips .chip").forEach((b) => b.classList.toggle("active", b === btn));
    });
  });

  bodyEl.querySelector("#btn-confirm-alight").addEventListener("click", async (ev) => {
    unlockAlertAudio();
    const plate = plateInput.value.trim().toUpperCase();
    if (!plate) {
      showToast("請先選擇或輸入公車車牌號碼");
      plateInput.focus();
      return;
    }
    const confirmBtn = ev.currentTarget; // currentTarget is gone after an await
    confirmBtn.disabled = true;
    try {
      await createAlightAlertDirect({
        routeKey,
        routeName,
        busId: plate,
        destGoBack,
        destStopName,
        destPos,
        destLat,
        destLon,
        leadStops,
      });
      modal.classList.remove("open");
    } catch (err) {
      showToast(err.message);
      confirmBtn.disabled = false;
    }
  });
}

export function openBoardingModal({
  fromLat,
  fromLon,
  fromName = "目前位置",
  toLat,
  toLon,
  toName = "目的地",
  poleId = null,
  finalName = "",
}) {
  const modal = document.getElementById("alert-modal");
  const titleEl = document.getElementById("alert-modal-title");
  const subEl = document.getElementById("alert-modal-sub");
  const bodyEl = document.getElementById("alert-modal-body");

  titleEl.textContent = `🏠 上車到站提醒：往「${toName}」`;
  // A leg of a trip with transfers: say so, or the target looks like the wrong destination
  subEl.textContent = finalName
    ? `前往「${finalName}」要轉乘，這裡只提醒其中一段：在「${fromName}」搭往「${toName}」的公車。`
    : `自動監控「${fromName}」周邊所有能直達「${toName}」的公車，每班車進站前都會主動通知您！`;

  let leadMin = 8;
  let durMin = 45;

  bodyEl.innerHTML = `
    <div>
      <div style="font-weight:700;margin-bottom:6px;">1. 公車進站前幾分鐘提醒您出發去站牌？</div>
      <div id="board-lead-chips" class="chips-row">
        <button class="chip" data-min="5" type="button">進站前 5 分鐘</button>
        <button class="chip active" data-min="8" type="button">進站前 8 分鐘（推薦）</button>
        <button class="chip" data-min="12" type="button">進站前 12 分鐘</button>
      </div>
    </div>

    <div>
      <div style="font-weight:700;margin-bottom:6px;">2. 持續監控多久？（沒搭上這班，下一班快到會再通知）</div>
      <div id="board-dur-chips" class="chips-row">
        <button class="chip" data-dur="30" type="button">30 分鐘</button>
        <button class="chip active" data-dur="45" type="button">45 分鐘</button>
        <button class="chip" data-dur="90" type="button">90 分鐘</button>
      </div>
    </div>

    ${deliveryHintHtml()}
    ${backgroundSoundOptionHtml()}

    <div class="meta-line" style="margin:0;font-size:12px;">
      💡 上車後可按底部監控列的「🎯 已上車 ➔ 下車提醒」一鍵切換追蹤下車。
    </div>

    <div style="display:flex;gap:8px;flex-wrap:wrap;">
      <button id="btn-confirm-board" class="btn btn-primary" style="flex:1;" type="button">🔔 開始監控往「${escapeHtml(toName)}」的公車</button>
      <button class="btn btn-soft js-test-alarm" type="button">🔊 測試響鈴</button>
    </div>
  `;

  modal.classList.add("open");

  bindBackgroundSoundOption(bodyEl);
  bodyEl.querySelector(".js-test-alarm")?.addEventListener("click", () => {
    playAlertChimeAndSpeak("測試提醒", "這是公車上車提醒的鈴聲、震動與語音播報測試！");
    showToast("🔊 已播放測試警報音、震動與語音");
  });

  bodyEl.querySelectorAll("#board-lead-chips .chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      leadMin = Number(btn.dataset.min) || 8;
      bodyEl.querySelectorAll("#board-lead-chips .chip").forEach((b) => b.classList.toggle("active", b === btn));
    });
  });

  bodyEl.querySelectorAll("#board-dur-chips .chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      durMin = Number(btn.dataset.dur) || 45;
      bodyEl.querySelectorAll("#board-dur-chips .chip").forEach((b) => b.classList.toggle("active", b === btn));
    });
  });

  bodyEl.querySelector("#btn-confirm-board").addEventListener("click", async (ev) => {
    unlockAlertAudio();
    const confirmBtn = ev.currentTarget; // currentTarget is gone after an await
    confirmBtn.disabled = true;
    try {
      const subscription = await ensurePushSubscription();
      const res = await apiFetch("/api/alerts/board", {
        method: "POST",
        body: JSON.stringify({
          client_id: getClientId(),
          from_lat: fromLat,
          from_lon: fromLon,
          from_name: fromName,
          to_lat: toLat,
          to_lon: toLon,
          to_name: toName,
          pole_id: poleId,
          lead_minutes: leadMin,
          duration_minutes: durMin,
          subscription,
        }),
      });
      for (const evt of res.alert?.events || []) {
        seenEventIds.add(evt.id);
      }
      modal.classList.remove("open");
      showToast(`🏠 已開啟往「${toName}」上車提醒！有車進站前 ${leadMin} 分鐘內會通知您${pushOffNote(subscription)}`, subscription ? 2600 : 6000);
      await refreshAlerts(false);
    } catch (err) {
      showToast(err.message);
      confirmBtn.disabled = false;
    }
  });
}

export function openStopBoardingModal({ routeKey, routeName, goBack = "0", stopKey = "", stopName = "" }) {
  const modal = document.getElementById("alert-modal");
  const titleEl = document.getElementById("alert-modal-title");
  const subEl = document.getElementById("alert-modal-sub");
  const bodyEl = document.getElementById("alert-modal-body");

  titleEl.textContent = `🔔 上車提醒：${routeName} ➔「${stopName}」`;
  subEl.textContent = `鎖定 ${routeName} 進站「${stopName}」，提前提醒出發＋剩 3 分鐘再次催促上車！`;

  let leadMin = 8;
  let durMin = 45;

  bodyEl.innerHTML = `
    <div>
      <div style="font-weight:700;margin-bottom:6px;">1. 公車進站前幾分鐘提醒您？</div>
      <div id="bstop-lead-chips" class="chips-row">
        <button class="chip" data-min="5" type="button">前 5 分鐘</button>
        <button class="chip active" data-min="8" type="button">前 8 分鐘（推薦）</button>
        <button class="chip" data-min="10" type="button">前 10 分鐘</button>
        <button class="chip" data-min="12" type="button">前 12 分鐘</button>
      </div>
    </div>

    <div>
      <div style="font-weight:700;margin-bottom:6px;">2. 持續監控多久？</div>
      <div id="bstop-dur-chips" class="chips-row">
        <button class="chip" data-dur="30" type="button">30 分鐘</button>
        <button class="chip active" data-dur="45" type="button">45 分鐘</button>
        <button class="chip" data-dur="90" type="button">90 分鐘</button>
      </div>
    </div>

    ${deliveryHintHtml()}
    ${backgroundSoundOptionHtml()}

    <div class="meta-line" style="margin:0;font-size:12px;">
      💡 到點會連續震動＋高音量警報＋語音播報；剩 3 分鐘時會再提醒一次；沒按「我知道了」會再通知 2 次。
    </div>

    <div style="display:flex;gap:8px;flex-wrap:wrap;">
      <button id="btn-confirm-bstop" class="btn btn-primary" style="flex:1;" type="button">🔔 開啟 ${escapeHtml(routeName)}「${escapeHtml(stopName)}」上車提醒</button>
      <button class="btn btn-soft js-test-alarm" type="button">🔊 測試響鈴</button>
    </div>
  `;

  modal.classList.add("open");

  bindBackgroundSoundOption(bodyEl);
  bodyEl.querySelector(".js-test-alarm")?.addEventListener("click", () => {
    playAlertChimeAndSpeak("測試提醒", `${routeName} 即將進站 ${stopName}，這是鈴聲與震動測試！`);
    showToast("🔊 已播放測試警報音、震動與語音");
  });

  bodyEl.querySelectorAll("#bstop-lead-chips .chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      leadMin = Number(btn.dataset.min) || 8;
      bodyEl.querySelectorAll("#bstop-lead-chips .chip").forEach((b) => b.classList.toggle("active", b === btn));
    });
  });

  bodyEl.querySelectorAll("#bstop-dur-chips .chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      durMin = Number(btn.dataset.dur) || 45;
      bodyEl.querySelectorAll("#bstop-dur-chips .chip").forEach((b) => b.classList.toggle("active", b === btn));
    });
  });

  bodyEl.querySelector("#btn-confirm-bstop").addEventListener("click", async (ev) => {
    unlockAlertAudio();
    const confirmBtn = ev.currentTarget; // currentTarget is gone after an await
    confirmBtn.disabled = true;
    try {
      const subscription = await ensurePushSubscription();
      const res = await apiFetch("/api/alerts/board-stop", {
        method: "POST",
        body: JSON.stringify({
          client_id: getClientId(),
          route_key: routeKey,
          route_name: routeName,
          go_back: goBack,
          stop_key: stopKey,
          stop_name: stopName,
          lead_minutes: leadMin,
          duration_minutes: durMin,
          subscription,
        }),
      });
      for (const evt of res.alert?.events || []) {
        seenEventIds.add(evt.id);
      }
      modal.classList.remove("open");
      showToast(`🚌 已開啟 ${routeName}「${stopName}」上車提醒（進站前 ${leadMin} 分鐘通知）${pushOffNote(subscription)}`, subscription ? 2600 : 6000);
      await refreshAlerts(false);
    } catch (err) {
      showToast(err.message);
      confirmBtn.disabled = false;
    }
  });
}

export function initAlertsModule({ skipInitialFetch = false } = {}) {
  const modal = document.getElementById("alert-modal");
  document.getElementById("alert-modal-close")?.addEventListener("click", () => {
    modal.classList.remove("open");
  });
  modal?.addEventListener("click", (e) => {
    if (e.target === modal) modal.classList.remove("open");
  });

  window.addEventListener("twtf:location", () => checkGpsAlightProximity());

  navigator.serviceWorker?.addEventListener("message", (e) => {
    const { type, alertId } = e.data || {};
    if (!alertId) return;
    if (type === "twtf-push-received") {
      pushConfirmed.add(alertId);
      renderAlertBar();
    } else if (type === "twtf-alert-ack") {
      ackedAlertUntil.set(alertId, Date.now() + 30000);
      endAlarm();
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && currentAlerts.length) {
      refreshAlerts(false);
      checkGpsAlightProximity();
      syncWakeLock(currentAlerts.some((a) => !a.completed));
    }
  });

  if (!skipInitialFetch) refreshAlerts(true);
}
