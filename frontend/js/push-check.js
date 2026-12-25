/** Push registration of this device, and the "通知檢查" window that shows which step is broken. */

import { apiFetch, escapeHtml } from "./api.js";

const RECEIVE_WAIT_MS = 15000;
const BACKGROUND_DELAY_SEC = 10;
const BACKGROUND_WAIT_MS = 60000;
const ICONS = { ok: "✅", bad: "❌", run: "⏳", wait: "▫️" };

let checkSeq = 0; // a newer check (or closing the window) makes an older one stop drawing
const receivedPushes = new Map(); // test id -> { hidden }
const receiveWaiters = new Map();

export function urlBase64ToUint8Array(base64String) {
  const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
  const rawData = globalThis.atob(base64);
  const out = new Uint8Array(rawData.length);
  for (let i = 0; i < rawData.length; i++) {
    out[i] = rawData.charCodeAt(i);
  }
  return out;
}

/** A subscription only accepts pushes signed with the key it was made with. Unknown key = assume it fits. */
export function subscriptionMatchesKey(sub, publicKey) {
  const used = sub?.options?.applicationServerKey;
  if (!used || !publicKey) return true;
  const a = new Uint8Array(used);
  const b = urlBase64ToUint8Array(publicKey);
  return a.length === b.length && a.every((v, i) => v === b[i]);
}

/** Get this device's subscription, making a new one when missing, outdated or `renew`. Throws on failure. */
export async function getPushSubscription(reg, { renew = false } = {}) {
  let sub = await reg.pushManager.getSubscription();
  let publicKey = "";
  try {
    publicKey = (await apiFetch("/api/alerts/vapid-public-key")).public_key || "";
  } catch (err) {
    if (!sub || renew) throw err;
  }
  if (sub && (renew || !subscriptionMatchesKey(sub, publicKey))) {
    if (!publicKey) throw new Error("主機沒有推播金鑰");
    await sub.unsubscribe();
    sub = null;
  }
  if (!sub) {
    if (!publicKey) throw new Error("主機沒有推播金鑰");
    sub = await reg.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: urlBase64ToUint8Array(publicKey),
    });
  }
  return sub;
}

/** Same as above for setting an alert: null when this device cannot get pushes. */
export async function ensurePushSubscription() {
  if (!("Notification" in window) || !("serviceWorker" in navigator)) return null;
  try {
    let perm = Notification.permission;
    if (perm === "default") perm = await Notification.requestPermission();
    if (perm !== "granted") return null;
    const reg = await navigator.serviceWorker.ready;
    if (!reg.pushManager) return null;
    return (await getPushSubscription(reg)).toJSON();
  } catch {
    return null;
  }
}

/** What the user should do about a failed step. */
export function pushFixText(problem, ua = "") {
  const ios = /iPhone|iPad|iPod/i.test(ua);
  const texts = {
    unsupported: ios
      ? "iPhone 要先按「分享 → 加入主畫面」，再從桌面圖示開啟台灣通。"
      : "這個瀏覽器不支援通知，請改用 Chrome 開啟台灣通（不要用 LINE、Facebook 內建的瀏覽器）。",
    denied: ios
      ? "到 iPhone「設定 → 通知 → 台灣通」打開允許通知，再回來檢查。"
      : "通知被封鎖了。在 Chrome 開啟台灣通，按網址列左邊的圖示 → 權限 → 通知 → 允許；再到手機「設定 → 應用程式 → Chrome → 通知」確認有打開。",
    dismissed: "還沒允許通知。請再按一次「開始檢查」，跳出詢問時選「允許」。",
    worker: "台灣通的背景程式沒有啟動。請關掉台灣通再重新開啟，然後再檢查一次。",
    register: "向手機的推播服務登記失敗。請確認網路正常、沒有開啟阻擋廣告的 VPN，再檢查一次。",
    server: "連不上台灣通主機，請確認網路後再檢查一次。",
    send: "推播服務沒有接受這則通知，已經重新登記過仍然失敗。請過幾分鐘再檢查一次。",
    receive:
      "通知已送出，但手機沒有收到。請確認網路正常，並到手機「設定 → 應用程式 → Chrome → 電池」改成「不受限制」，再檢查一次。",
    background:
      "開著時收得到，切走後沒收到，多半是手機省電功能擋住了。請到「設定 → 應用程式 → Chrome → 電池」改成「不受限制」，並關閉省電模式。",
  };
  return texts[problem] || "";
}

function waitForPush(testId, timeoutMs) {
  if (receivedPushes.has(testId)) return Promise.resolve(receivedPushes.get(testId));
  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      receiveWaiters.delete(testId);
      resolve(receivedPushes.get(testId) || null);
    }, timeoutMs);
    receiveWaiters.set(testId, (hit) => {
      clearTimeout(timer);
      receiveWaiters.delete(testId);
      resolve(hit);
    });
  });
}

const newTestId = () => `check-${Date.now().toString(36)}${Math.random().toString(36).slice(2, 7)}`;

function sendTest(sub, testId, delaySeconds = 0) {
  return apiFetch("/api/alerts/test-push", {
    method: "POST",
    body: JSON.stringify({ subscription: sub.toJSON(), test_id: testId, delay_seconds: delaySeconds }),
  });
}

/**
 * Walk through every step a notification needs. `onStep(id, status, note)` draws progress.
 * Returns { ok, problem, sub, renewed }.
 */
export async function runPushCheck(onStep) {
  const fail = (id, problem) => {
    onStep(id, "bad", pushFixText(problem, navigator.userAgent));
    return { ok: false, problem };
  };

  onStep("support", "run");
  if (!("Notification" in window) || !("serviceWorker" in navigator) || !("PushManager" in window)) {
    return fail("support", "unsupported");
  }
  onStep("support", "ok");

  onStep("permission", "run");
  let perm = Notification.permission;
  if (perm === "default") perm = await Notification.requestPermission();
  if (perm !== "granted") return fail("permission", perm === "denied" ? "denied" : "dismissed");
  onStep("permission", "ok");

  onStep("register", "run");
  // `ready` never settles when the worker failed to install
  const reg = await Promise.race([navigator.serviceWorker.ready, new Promise((r) => setTimeout(r, 8000, null))]);
  if (!reg?.pushManager) return fail("register", "worker");
  const before = (await reg.pushManager.getSubscription().catch(() => null))?.endpoint || "";
  let sub;
  try {
    sub = await getPushSubscription(reg);
  } catch (err) {
    return fail("register", err instanceof DOMException ? "register" : "server");
  }
  onStep("register", "ok");

  onStep("send", "run");
  let testId = newTestId();
  let sent;
  try {
    sent = await sendTest(sub, testId);
    if (sent.push_state === "gone" || sent.push_state === "rejected") {
      // The push service no longer accepts this registration: make a new one and try once more
      try {
        sub = await getPushSubscription(reg, { renew: true });
      } catch (err) {
        return fail("register", err instanceof DOMException ? "register" : "server");
      }
      testId = newTestId();
      sent = await sendTest(sub, testId);
    }
  } catch (err) {
    onStep("send", "bad", err?.message || pushFixText("server"));
    return { ok: false, problem: "server" };
  }
  if (sent.push_state !== "ok") return fail("send", "send");
  const renewed = Boolean(before) && before !== sub.endpoint;
  if (renewed) onStep("register", "ok", "原本的登記已失效，已自動重新登記。進行中的提醒請關閉後重新開啟。");
  onStep("send", "ok");

  onStep("receive", "run");
  if (!(await waitForPush(testId, RECEIVE_WAIT_MS))) return fail("receive", "receive");
  onStep("receive", "ok");
  return { ok: true, problem: "", sub, renewed };
}

const STEPS = [
  ["support", "瀏覽器支援"],
  ["permission", "通知權限"],
  ["register", "裝置登記"],
  ["send", "主機送出通知"],
  ["receive", "裝置收到通知"],
];

function stepsHtml(status) {
  return STEPS.map(([id, label]) => {
    const s = status[id] || { state: "wait", note: "" };
    return `
      <div class="route-row" style="cursor:default;align-items:flex-start;">
        <span>${ICONS[s.state]} ${label}${
          s.note ? `<span class="meta-line" style="display:block;margin:4px 0 0;">${escapeHtml(s.note)}</span>` : ""
        }</span>
      </div>`;
  }).join("");
}

export function openPushCheck() {
  const modal = document.getElementById("alert-modal");
  const bodyEl = document.getElementById("alert-modal-body");
  document.getElementById("alert-modal-title").textContent = "🔔 通知檢查";
  document.getElementById("alert-modal-sub").textContent = "找出收不到通知是卡在哪一步，能修的會自動修好";
  bodyEl.innerHTML = `
    <div id="push-check-steps">${stepsHtml({})}</div>
    <div id="push-check-result" aria-live="polite"></div>
    <button id="btn-push-check" class="btn btn-primary" type="button">開始檢查</button>
  `;
  modal.classList.add("open");
  checkSeq += 1;

  const btn = bodyEl.querySelector("#btn-push-check");
  btn.addEventListener("click", async () => {
    const seq = ++checkSeq;
    const live = () => seq === checkSeq && btn.isConnected;
    const status = {};
    const resultEl = bodyEl.querySelector("#push-check-result");
    btn.disabled = true;
    btn.textContent = "檢查中…";
    resultEl.innerHTML = "";
    const result = await runPushCheck((id, state, note = "") => {
      status[id] = { state, note };
      if (live()) bodyEl.querySelector("#push-check-steps").innerHTML = stepsHtml(status);
    }).catch((err) => ({ ok: false, message: err?.message || "檢查中斷，請再試一次" }));
    if (!live()) return;
    btn.disabled = false;
    btn.textContent = "再檢查一次";
    btn.className = result.ok ? "btn btn-soft" : "btn btn-primary";
    if (result.ok) {
      showBackgroundTest(resultEl, result.sub, live);
    } else {
      resultEl.innerHTML = `<div class="status-banner warning" role="alert">${escapeHtml(
        result.message || "還收不到通知，請依上面 ❌ 的說明處理後再檢查一次。"
      )}</div>`;
    }
  });
}

/** Second half: the real question is whether it arrives while another app is on screen. */
function showBackgroundTest(root, sub, live) {
  root.innerHTML = `
    <div class="status-banner verified">通知送得到這支裝置。</div>
    <div class="meta-line" style="margin:8px 0;">
      沒看到或沒聽到聲音？請檢查手機的勿擾模式、通知音量，以及 Chrome 裡台灣通的通知是否設成靜音。
    </div>
    <button class="btn btn-primary js-bg-push" type="button" style="width:100%;">切到別的畫面再測一次（${BACKGROUND_DELAY_SEC} 秒後送出）</button>
    <div class="js-bg-result" style="margin:8px 0;"></div>
  `;
  const btn = root.querySelector(".js-bg-push");
  const out = root.querySelector(".js-bg-result");
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    const testId = newTestId();
    const finish = (cls, text) => {
      if (!live() || !out.isConnected) return;
      out.innerHTML = `<div class="status-banner ${cls}">${escapeHtml(text)}</div>`;
      btn.disabled = false;
    };
    try {
      await sendTest(sub, testId, BACKGROUND_DELAY_SEC);
    } catch (err) {
      finish("warning", err?.message || pushFixText("server"));
      return;
    }
    out.innerHTML = `<div class="status-banner warning">現在請切到別的 App 或鎖定螢幕，等約 ${BACKGROUND_DELAY_SEC} 秒，再回來看結果。</div>`;
    const hit = await waitForPush(testId, BACKGROUND_WAIT_MS);
    if (!hit) finish("warning", pushFixText("background", navigator.userAgent));
    else if (hit.hidden) finish("verified", "✅ 切到別的畫面時也收到了，公車提醒可以正常通知你。");
    else finish("warning", "有收到，但當時台灣通還開在畫面上。請再按一次，並在 10 秒內切到別的 App。");
  });
}

export function initPushCheck() {
  navigator.serviceWorker?.addEventListener("message", (e) => {
    const { type, alertId, hidden } = e.data || {};
    if (type !== "twtf-push-received" || !String(alertId || "").startsWith("check-")) return;
    const hit = { hidden: Boolean(hidden) };
    receivedPushes.set(alertId, hit);
    receiveWaiters.get(alertId)?.(hit);
  });
}
