/** Continuous GPS tracking while the app is visible, plus "fresh enough" lookups.
 *
 * - startLocationTracking(): watchPosition while visible; paused in background to save battery.
 * - getFreshLocation(): resolves once a recent fix exists (or a one-shot attempt ends).
 * - Every update fires window "twtf:location" with { moved, first }.
 * Location stays in the browser; it is only sent to this app's own API as query params.
 */

import { showToast, state } from "./api.js";
import { pickPlace } from "./place-picker.js";

const WATCH_OPTIONS = { enableHighAccuracy: true, maximumAge: 10000, timeout: 20000 };

state.gpsStatus = navigator.geolocation ? "pending" : "unavailable"; // pending | ok | denied | error | unavailable
state.gpsAccuracy = null;
state.gpsAt = 0;
state.heading = null; // degrees clockwise from north, or null when unknown
state.headingSource = null; // "compass" | "gps" | null

let watchId = null;

// ---- Heading: phone compass when available, else direction of travel from GPS ----
const COMPASS_FRESH_MS = 3000;
const GPS_HEADING_FRESH_MS = 20000;
const MIN_MOVE_FOR_HEADING_M = 8;
let compassHeading = null;
let compassAt = 0;
let gpsHeading = null;
let gpsHeadingAt = 0;
let lastFixForHeading = null;
let compassListening = false;
let lastHeadingEmit = 0;
let lastEmittedHeading = null;

function bearingDeg(lat1, lon1, lat2, lon2) {
  const toRad = (d) => (d * Math.PI) / 180;
  const y = Math.sin(toRad(lon2 - lon1)) * Math.cos(toRad(lat2));
  const x =
    Math.cos(toRad(lat1)) * Math.sin(toRad(lat2)) -
    Math.sin(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.cos(toRad(lon2 - lon1));
  return ((Math.atan2(y, x) * 180) / Math.PI + 360) % 360;
}

function refreshHeading(force = false) {
  const now = Date.now();
  let heading = null;
  let source = null;
  if (compassHeading != null && now - compassAt < COMPASS_FRESH_MS) {
    heading = compassHeading;
    source = "compass";
  } else if (gpsHeading != null && now - gpsHeadingAt < GPS_HEADING_FRESH_MS) {
    heading = gpsHeading;
    source = "gps";
  }
  state.heading = heading;
  state.headingSource = source;
  // Throttle: at most ~4 updates/s, and only when it turned a few degrees (don't re-emit null -> null)
  const turned =
    heading === lastEmittedHeading
      ? false
      : heading == null || lastEmittedHeading == null || Math.abs(((heading - lastEmittedHeading + 540) % 360) - 180) >= 4;
  if (force || (now - lastHeadingEmit > 250 && turned)) {
    lastHeadingEmit = now;
    lastEmittedHeading = heading;
    window.dispatchEvent(new CustomEvent("twtf:heading", { detail: { heading, source } }));
  }
}

function onOrientation(e) {
  let heading = null;
  if (typeof e.webkitCompassHeading === "number" && !Number.isNaN(e.webkitCompassHeading)) {
    heading = e.webkitCompassHeading; // iOS: already clockwise from north
  } else if ((e.absolute || e.type === "deviceorientationabsolute") && typeof e.alpha === "number") {
    heading = (360 - e.alpha) % 360; // Android: alpha is counter-clockwise from north
  }
  if (heading == null) return;
  const screenAngle = (screen.orientation && screen.orientation.angle) || window.orientation || 0;
  compassHeading = (heading + screenAngle + 360) % 360;
  compassAt = Date.now();
  refreshHeading();
}

function listenCompass() {
  if (compassListening) return;
  compassListening = true;
  if ("ondeviceorientationabsolute" in window) {
    window.addEventListener("deviceorientationabsolute", onOrientation);
  } else {
    window.addEventListener("deviceorientation", onOrientation);
  }
}

function stopCompass() {
  if (!compassListening) return;
  compassListening = false;
  window.removeEventListener("deviceorientationabsolute", onOrientation);
  window.removeEventListener("deviceorientation", onOrientation);
}

/** Whether this phone needs a tap to allow the compass (iPhone / iPad). */
export function compassNeedsPermission() {
  return typeof DeviceOrientationEvent !== "undefined" && typeof DeviceOrientationEvent.requestPermission === "function";
}

/**
 * Start the compass. On iPhone this must be called from a tap (Safari only asks for
 * permission inside a user gesture); elsewhere it just starts listening.
 * Resolves true if compass readings are allowed.
 */
export async function enableCompass() {
  if (typeof DeviceOrientationEvent === "undefined") return false;
  if (compassNeedsPermission()) {
    try {
      const result = await DeviceOrientationEvent.requestPermission();
      if (result !== "granted") return false;
    } catch {
      return false;
    }
  }
  listenCompass();
  return true;
}

function updateGpsHeading(pos) {
  const c = pos.coords;
  if (typeof c.heading === "number" && !Number.isNaN(c.heading) && (c.speed ?? 0) > 0.6) {
    gpsHeading = c.heading;
    gpsHeadingAt = Date.now();
  } else if (lastFixForHeading) {
    const moved = distanceM(lastFixForHeading.lat, lastFixForHeading.lon, c.latitude, c.longitude);
    // Only trust a direction of travel when the move is bigger than the GPS jitter
    if (moved >= Math.max(MIN_MOVE_FOR_HEADING_M, (c.accuracy || 0) * 0.8)) {
      gpsHeading = bearingDeg(lastFixForHeading.lat, lastFixForHeading.lon, c.latitude, c.longitude);
      gpsHeadingAt = Date.now();
      lastFixForHeading = { lat: c.latitude, lon: c.longitude };
    }
    refreshHeading();
    return;
  }
  lastFixForHeading = { lat: c.latitude, lon: c.longitude };
  refreshHeading();
}

export { bearingDeg, distanceM };

function distanceM(lat1, lon1, lat2, lon2) {
  const toRad = (d) => (d * Math.PI) / 180;
  const dLat = toRad(lat2 - lat1);
  const dLon = toRad(lon2 - lon1);
  const a = Math.sin(dLat / 2) ** 2 + Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) ** 2;
  return 2 * 6371000 * Math.asin(Math.sqrt(a));
}

function emit(detail) {
  window.dispatchEvent(new CustomEvent("twtf:location", { detail }));
}

function onPosition(pos) {
  const first = !state.hasRealGps;
  const moved = first ? Infinity : distanceM(state.userLat, state.userLon, pos.coords.latitude, pos.coords.longitude);
  state.userLat = pos.coords.latitude;
  state.userLon = pos.coords.longitude;
  state.gpsAccuracy = pos.coords.accuracy;
  state.gpsAt = Date.now();
  state.hasRealGps = true;
  state.gpsStatus = "ok";
  updateGpsHeading(pos);
  emit({ moved, first });
}

function onError(err) {
  // A place the user picked stays in use until a real GPS fix replaces it
  if (state.gpsStatus === "manual") {
    emit({ moved: 0, first: false, error: true });
    return;
  }
  if (err && err.code === 1) {
    state.gpsStatus = "denied";
  } else if (!state.hasRealGps) {
    state.gpsStatus = "error";
  }
  emit({ moved: 0, first: false, error: true });
}

function startWatch() {
  if (!navigator.geolocation || watchId !== null || state.gpsStatus === "denied") return;
  watchId = navigator.geolocation.watchPosition(onPosition, onError, WATCH_OPTIONS);
}

function stopWatch() {
  if (watchId !== null && navigator.geolocation) {
    navigator.geolocation.clearWatch(watchId);
  }
  watchId = null;
}

export function startLocationTracking() {
  if (!navigator.geolocation) {
    emit({ moved: 0, first: false, error: true });
    return;
  }
  startWatch();
  // Android / desktop: the compass needs no permission, so start it right away
  if (!compassNeedsPermission()) enableCompass();
  // Let a stale heading (compass stopped, stood still for a while) fade out of the UI
  setInterval(() => {
    if (!document.hidden) refreshHeading();
  }, 2000);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      stopWatch();
      stopCompass();
    } else {
      startWatch();
      if (!compassNeedsPermission() || compassWasGranted) listenCompass();
    }
  });
}

let compassWasGranted = false;
window.addEventListener("twtf:heading", (e) => {
  if (e.detail?.source === "compass") compassWasGranted = true;
});

/** Resolve true when a GPS fix no older than maxAgeMs is available (one-shot attempt if needed). */
export function getFreshLocation({ maxAgeMs = 60000, timeoutMs = 6000 } = {}) {
  if (state.hasRealGps && Date.now() - state.gpsAt <= maxAgeMs) return Promise.resolve(true);
  if (!navigator.geolocation || state.gpsStatus === "denied") return Promise.resolve(false);
  return new Promise((resolve) => {
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        onPosition(pos);
        resolve(true);
      },
      (err) => {
        onError(err);
        resolve(state.hasRealGps);
      },
      { enableHighAccuracy: true, timeout: timeoutMs, maximumAge: maxAgeMs }
    );
  });
}

/** Short status text for the UI, e.g. "📍 GPS 定位・誤差約 12m". */
export function locationStatusText() {
  switch (state.gpsStatus) {
    case "ok": {
      const ageMin = Math.floor((Date.now() - state.gpsAt) / 60000);
      const acc = state.gpsAccuracy != null ? `・誤差約 ${Math.round(state.gpsAccuracy)}m` : "";
      return `📍 GPS 定位${acc}${ageMin >= 2 ? `（${ageMin} 分鐘前）` : ""}`;
    }
    case "manual":
      return `📍 你選的位置：${state.manualPlaceName || "自訂地點"}（GPS 恢復後自動改回）`;
    case "pending":
      return "📍 定位中…";
    case "denied":
      return "⚠️ 未開啟定位權限，目前用預設位置（台北小南門）。請到瀏覽器設定允許定位";
    default:
      return "⚠️ 暫時無法定位，目前用預設位置（台北小南門）";
  }
}

export function locationIsDefault() {
  return !state.hasRealGps && state.gpsStatus !== "manual";
}

/** "距你" / "距預設位置" / "距「picked place」": what distances to the user are measured from. */
export function distanceFromLabel() {
  if (state.gpsStatus === "manual") return `距「${state.manualPlaceName || "你選的位置"}」`;
  return locationIsDefault() ? "距預設位置" : "距你";
}

/** Use a picked place as "my location" for this visit (GPS denied / unavailable indoors). */
export function setManualLocation({ name, lat, lon }) {
  state.userLat = lat;
  state.userLon = lon;
  state.manualPlaceName = name;
  state.gpsStatus = "manual";
  state.gpsAccuracy = null;
  emit({ moved: Infinity, first: true, manual: true });
}

/** Small button shown next to "using the default location" warnings. */
export function pickLocationButtonHtml() {
  return locationIsDefault()
    ? `<button class="btn btn-outline btn-sm js-pick-my-location" type="button">📍 選擇我的位置</button>`
    : "";
}

document.addEventListener("click", async (e) => {
  const btn = e.target.closest?.(".js-pick-my-location");
  if (!btn) return;
  e.preventDefault();
  e.stopPropagation();
  const place = await pickPlace({
    title: "選擇我的位置",
    subtitle: "定位不到時先用這裡當你的位置（GPS 恢復後自動改回）",
    placeholder: "輸入你現在附近的地址、站名或地標",
  });
  if (!place) return;
  setManualLocation(place);
  showToast(`已把「${place.name}」當作你的位置`);
});
