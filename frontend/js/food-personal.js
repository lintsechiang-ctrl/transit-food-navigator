/** Per-device food memory: favourites and "ate here" history. Stored only in this browser. */

const FAV_KEY = "twtf_food_favorites";
const EATEN_KEY = "twtf_food_eaten";
const NOTES_KEY = "twtf_food_notes";
const MAX_FAVORITES = 60;
const MAX_EATEN = 120;
const MAX_NOTES = 200;
const DAY_MS = 86400000;

/** Stable key for a place: Google place_id, or name + rounded position for OSM results. */
export function placeKey(p) {
  if (p.place_id) return p.place_id;
  return `${p.name}@${Number(p.lat).toFixed(4)},${Number(p.lon).toFixed(4)}`;
}

function read(key, fallback) {
  try {
    const raw = JSON.parse(localStorage.getItem(key) || "null");
    return raw ?? fallback;
  } catch {
    return fallback;
  }
}

function write(key, value) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
    return true;
  } catch {
    return false;
  }
}

function snapshot(p) {
  return {
    key: placeKey(p),
    place_id: p.place_id || null,
    name: p.name,
    address: p.address || "",
    lat: p.lat,
    lon: p.lon,
    rating: p.rating ?? null,
    google_maps_url: p.google_maps_url || "",
    // Weekly hours (without the dated 7-day part) so the saved list can say "open now"
    hours: p.hours && p.hours_source !== "osm" ? { always_open: Boolean(p.hours.always_open), spans: p.hours.spans || [] } : null,
  };
}

// ---- favourites ----
export function getFavorites() {
  const list = read(FAV_KEY, []);
  return Array.isArray(list) ? list : [];
}

export function isFavorite(p) {
  const k = placeKey(p);
  return getFavorites().some((f) => f.key === k);
}

/** Returns true if the place is now a favourite. */
export function toggleFavorite(p) {
  const k = placeKey(p);
  const list = getFavorites();
  const idx = list.findIndex((f) => f.key === k);
  if (idx >= 0) {
    list.splice(idx, 1);
    write(FAV_KEY, list);
    return false;
  }
  list.unshift({ ...snapshot(p), saved_at: Date.now() });
  write(FAV_KEY, list.slice(0, MAX_FAVORITES));
  return true;
}

// ---- "ate here" history ----
export function getEatenHistory() {
  const list = read(EATEN_KEY, []);
  return Array.isArray(list) ? list : [];
}

export function lastEatenAt(p) {
  const k = placeKey(p);
  const hit = getEatenHistory().find((e) => e.key === k);
  return hit ? hit.at : null;
}

/** Record a visit today (calling twice on the same day just keeps one entry). */
export function markEaten(p) {
  const k = placeKey(p);
  const list = getEatenHistory().filter((e) => e.key !== k);
  list.unshift({ ...snapshot(p), at: Date.now() });
  write(EATEN_KEY, list.slice(0, MAX_EATEN));
}

export function unmarkEaten(p) {
  const k = placeKey(p);
  write(EATEN_KEY, getEatenHistory().filter((e) => e.key !== k));
}

const TAIPEI_OFFSET_MS = 8 * 3600 * 1000; // Taiwan has no daylight saving

/** Calendar days between two times in Taiwan (0 = same day, 1 = yesterday…). */
export function daysSince(ts, now = Date.now()) {
  if (ts == null) return null;
  const day = (t) => Math.floor((t + TAIPEI_OFFSET_MS) / DAY_MS);
  return Math.max(0, day(now) - day(ts));
}

// ---- personal notes & "do not revisit" flag ----
export function getAllNotes() {
  const obj = read(NOTES_KEY, {});
  return obj && typeof obj === "object" && !Array.isArray(obj) ? obj : {};
}

export function getPlaceNote(p) {
  if (!p) return null;
  const hit = getAllNotes()[placeKey(p)];
  if (!hit || (!hit.text && !hit.avoid && !hit.closed)) return null;
  return {
    text: String(hit.text || ""),
    avoid: Boolean(hit.avoid),
    closed: Boolean(hit.closed),
    updated_at: hit.updated_at || 0,
  };
}

/** Save a note; `closed` keeps its current value unless given. */
export function setPlaceNote(p, { text = "", avoid = false, closed } = {}) {
  const k = placeKey(p);
  const all = { ...getAllNotes() };
  const isClosed = Boolean(closed ?? all[k]?.closed);
  const cleaned = String(text || "").trim().slice(0, 120);
  const isAvoid = Boolean(avoid);
  if (!cleaned && !isAvoid && !isClosed) {
    delete all[k];
  } else {
    all[k] = {
      text: cleaned,
      avoid: isAvoid,
      updated_at: Date.now(),
      name: p.name || "",
      ...(isClosed ? { closed: true, lat: p.lat, lon: p.lon } : {}),
    };
    const keys = Object.keys(all);
    if (keys.length > MAX_NOTES) {
      keys
        .sort((a, b) => (all[a]?.updated_at || 0) - (all[b]?.updated_at || 0))
        .slice(0, keys.length - MAX_NOTES)
        .forEach((oldKey) => delete all[oldKey]);
    }
  }
  write(NOTES_KEY, all);
  return getPlaceNote(p);
}

/** The user says this shop is gone (or takes it back); keeps their note text. */
export function setMarkedClosed(p, closed) {
  const note = getPlaceNote(p);
  return setPlaceNote(p, { text: note?.text, avoid: note?.avoid, closed });
}

/** Shops the user marked as closed, newest first. */
export function getMarkedClosed() {
  return Object.entries(getAllNotes())
    .filter(([, n]) => n?.closed)
    .map(([key, n]) => ({ key, name: n.name || "", lat: n.lat, lon: n.lon, at: n.updated_at || 0 }))
    .sort((a, b) => b.at - a.at);
}

/** Take a closed mark back by its stored key. */
export function unmarkClosed(key) {
  const all = { ...getAllNotes() };
  if (!all[key]) return;
  const { closed, lat, lon, ...rest } = all[key];
  if (rest.text || rest.avoid) all[key] = { ...rest, updated_at: Date.now() };
  else delete all[key];
  write(NOTES_KEY, all);
}

/** Snapshot used by the ranking code: { favorites: Set<key>, eatenDays: Map<key, days>, notes }. */
export function personalContext(now = Date.now()) {
  return {
    favorites: new Set(getFavorites().map((f) => f.key)),
    eatenDays: new Map(getEatenHistory().map((e) => [e.key, daysSince(e.at, now)])),
    notes: getAllNotes(),
  };
}
