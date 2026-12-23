/** Pure helpers for the food list: opening status, price estimate, and mode ranking. */

export const MINUTES_PER_WEEK = 7 * 1440;
const WEEKDAY_ZH = ["週日", "週一", "週二", "週三", "週四", "週五", "週六"];
const PRICE_LEVEL_TYPICAL = { 0: 0, 1: 150, 2: 350, 3: 750, 4: 1500 };

export const FOOD_MODES = [
  { id: "cheap", label: "🍜 快吃", hint: "平價（約 NT$250 內）・營業中・近的優先" },
  { id: "gathering", label: "🥂 聚餐", hint: "評分 4.2+・中高價位・離打烊還有 2 小時以上" },
  { id: "late_night", label: "🌙 宵夜", hint: "現在有開、至少還有 30 分鐘才打烊・近的優先" },
  { id: "all", label: "⭐ 全部", hint: "附近所有店家，依距離排序" },
];

const EATEN_RECENT_DAYS = 7;

/**
 * Mode that fits the time of day in Taiwan:
 * 21:00–03:59 宵夜; otherwise 全部 so food courts & alley shops aren't unexpectedly folded away.
 */
export function suggestModeForTime(mow) {
  const hour = Math.floor((mow % 1440) / 60);
  if (hour >= 21 || hour < 4) return "late_night";
  return "all";
}

/** Minute of the week in Taiwan time, Sunday 00:00 = 0 (same convention as the backend). */
export function taipeiMinuteOfWeek(date = new Date()) {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "Asia/Taipei",
    weekday: "short",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts(date);
  const get = (t) => parts.find((p) => p.type === t)?.value;
  const day = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"].indexOf(get("weekday"));
  return day * 1440 + Number(get("hour")) * 60 + Number(get("minute"));
}

function hhmm(minuteOfWeek) {
  const m = ((minuteOfWeek % 1440) + 1440) % 1440;
  return `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;
}

/**
 * Where an opening span really ends: Google splits shops open past midnight (or round the
 * clock on some days) into back-to-back periods, e.g. Mon 18:00–24:00 + Tue 00:00–02:00.
 */
export function chainedEnd(spans, start, end) {
  let realEnd = end;
  for (let guard = 0; guard < 14 && realEnd - start < MINUTES_PER_WEEK; guard++) {
    const next = spans.find(([s]) => (((s - realEnd) % MINUTES_PER_WEEK) + MINUTES_PER_WEEK) % MINUTES_PER_WEEK === 0);
    if (!next || next[1] - next[0] <= 0) break;
    realEnd += next[1] - next[0];
  }
  return realEnd;
}

const OSM_DAYS = { Su: 0, Mo: 1, Tu: 2, We: 3, Th: 4, Fr: 5, Sa: 6 };

/**
 * Weekly spans from a simple OpenStreetMap opening_hours value, e.g.
 * "Mo-Fr 11:00-14:00,17:00-21:00; Sa 11:00-20:00; Su off" or "24/7".
 * Returns { always_open, spans } or null for anything fancier (months, holidays only…).
 */
export function parseOsmHours(text) {
  const value = String(text || "").trim();
  if (!value) return null;
  if (value === "24/7") return { always_open: true, spans: [] };
  const perDay = new Array(7).fill(null); // null = not mentioned, [] = closed
  for (const raw of value.split(";")) {
    const rule = raw.trim();
    if (!rule) continue;
    const m = rule.match(/^((?:[A-Z][a-z]|PH|SH)(?:-[A-Z][a-z])?(?:\s*,\s*(?:[A-Z][a-z]|PH|SH)(?:-[A-Z][a-z])?)*)?\s*(.*)$/);
    if (!m) return null;
    let days = [0, 1, 2, 3, 4, 5, 6];
    if (m[1]) {
      days = [];
      for (const part of m[1].split(",").map((s) => s.trim())) {
        if (part === "PH" || part === "SH") continue; // public / school holidays: not modelled
        const [a, b] = part.split("-");
        if (!(a in OSM_DAYS) || (b && !(b in OSM_DAYS))) return null;
        let d = OSM_DAYS[a];
        const end = b ? OSM_DAYS[b] : d;
        days.push(d);
        while (d !== end) {
          d = (d + 1) % 7;
          days.push(d);
        }
      }
      if (!days.length) continue; // a holidays-only rule
    }
    const times = m[2].trim();
    let ranges = [];
    if (times && times !== "off" && times !== "closed") {
      for (const t of times.split(",").map((s) => s.trim())) {
        const tm = t.match(/^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})\+?$/);
        if (!tm) return null;
        const start = Number(tm[1]) * 60 + Number(tm[2]);
        let end = Number(tm[3]) * 60 + Number(tm[4]);
        if (start >= 1440 || end > 1440 * 2) return null;
        if (end <= start) end += 1440; // past midnight
        ranges.push([start, end]);
      }
    } else if (!times) {
      return null; // days without times
    }
    for (const d of days) perDay[d] = ranges;
  }
  const spans = [];
  perDay.forEach((ranges, d) => (ranges || []).forEach(([s, e]) => spans.push([d * 1440 + s, d * 1440 + e])));
  if (perDay.every((r) => r === null)) return null;
  spans.sort((a, b) => a[0] - b[0]);
  return { always_open: false, spans };
}

/** Today's date in Taiwan as YYYY-MM-DD. */
export function taipeiDate(date = new Date()) {
  return new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Taipei" }).format(date);
}

/**
 * Hours to judge by: Google's dated hours for the next 7 days (holidays, Lunar New Year)
 * while they still cover today, otherwise the regular weekly hours.
 */
export function effectiveHours(hours, nowMs = Date.now()) {
  if (!hours) return null;
  const cur = hours.current;
  if (cur && nowMs / 1000 < (cur.valid_until || 0)) {
    return { ...cur, special: (cur.special_dates || []).includes(taipeiDate(new Date(nowMs))) };
  }
  if (!hours.always_open && !(hours.spans || []).length) return null;
  return hours;
}

/**
 * Opening status from weekly spans.
 * Returns { state: "open" | "closing_soon" | "closed" | "unknown", minsLeft, label }.
 */
export function openInfo(place, mow) {
  if (place.business_status === "CLOSED_TEMPORARILY") {
    return { state: "closed", minsLeft: 0, label: "暫停營業" };
  }
  const hours = effectiveHours(place.hours);
  if (!hours) {
    if (place.open_now === true) return { state: "open", minsLeft: null, label: "營業中" };
    if (place.open_now === false) return { state: "closed", minsLeft: 0, label: "休息中" };
    return { state: "unknown", minsLeft: null, label: "" };
  }
  const info = spanInfo(hours, mow);
  // Holiday / Lunar New Year hours differ from the usual ones today: say so
  return hours.special && info.label ? { ...info, special: true, label: `${info.label}（特別營業時間）` } : info;
}

function spanInfo(hours, mow) {
  if (hours.always_open) return { state: "open", minsLeft: Infinity, label: "24 小時營業" };

  const spans = hours.spans || [];
  for (const [start, end] of spans) {
    for (const m of [mow, mow + MINUTES_PER_WEEK]) {
      if (start <= m && m < end) {
        const realEnd = chainedEnd(spans, start, end);
        if (realEnd - start >= MINUTES_PER_WEEK) return { state: "open", minsLeft: Infinity, label: "24 小時營業" };
        const minsLeft = realEnd - m;
        if (minsLeft <= 60) return { state: "closing_soon", minsLeft, label: `即將打烊・${hhmm(realEnd)}` };
        return { state: "open", minsLeft, label: `營業中・${hhmm(realEnd)} 打烊` };
      }
    }
  }

  // Closed: find the next opening time this week (wrapping)
  let best = null;
  for (const [start] of spans) {
    const delta = (((start - mow) % MINUTES_PER_WEEK) + MINUTES_PER_WEEK) % MINUTES_PER_WEEK;
    if (best === null || delta < best) best = delta;
  }
  if (best === null) return { state: "closed", minsLeft: 0, label: "休息中" };
  const openAt = mow + best;
  const todayIdx = Math.floor(mow / 1440);
  const dayIdx = Math.floor(openAt / 1440);
  const dayGap = dayIdx - todayIdx;
  const dayLabel = dayGap === 0 ? "今天" : dayGap === 1 ? "明天" : WEEKDAY_ZH[dayIdx % 7];
  return { state: "closed", minsLeft: 0, label: `休息中・${dayLabel} ${hhmm(openAt)} 開門` };
}

/** Typical spend per person in TWD, or null when unknown. */
export function pricePerPerson(place) {
  const from = place.price_from;
  const to = place.price_to;
  if (from != null && to != null) return Math.round((from + to) / 2);
  if (from != null) return from;
  if (to != null) return to;
  if (place.price_level != null && place.price_level in PRICE_LEVEL_TYPICAL) {
    return PRICE_LEVEL_TYPICAL[place.price_level];
  }
  // Fall back to the per-person range from an earlier AI analysis of this shop
  const note = place.dish_note;
  if (note?.price_from != null) {
    return note.price_to != null ? Math.round((note.price_from + note.price_to) / 2) : note.price_from;
  }
  return null;
}

/**
 * Did the user mark this shop as closed? The same shop has another key when it comes from another
 * source (Google / free map), so the same name within about 80 m counts too.
 */
export function isMarkedClosed(place, key, notes) {
  if (!notes) return false;
  if (notes[key]?.closed) return true;
  const name = normName(place.name);
  return Object.values(notes).some((n) => {
    if (!n?.closed || n.lat == null || place.lat == null || normName(n.name) !== name) return false;
    const dy = (n.lat - place.lat) * 111320;
    const dx = (n.lon - place.lon) * 111320 * Math.cos((place.lat * Math.PI) / 180);
    return Math.hypot(dx, dy) <= 80;
  });
}

export const AVOID_REASON = "你標記不再回訪";

export const GOOGLE_CLOSED_REASON = "Google 標示永久歇業";

/** OSM shop that Overture Maps (a fresher free map) can't find nearby, or marks closed. */
export const FREE_MAP_CLOSED_REASON = {
  missing: "其他免費地圖找不到，可能已歇業",
  closed: "其他免費地圖標示已歇業",
};

export const CLOSURE_REASON = {
  closed: "評論說可能已歇業",
  moved: "可能已搬遷",
  temporary: "可能暫停營業",
};

/** Closure warning that applies in every mode (null when none). */
export function closureReason(place) {
  if (place.closure_flag?.source === "google") return GOOGLE_CLOSED_REASON;
  if (place.business_status === "CLOSED_TEMPORARILY") return "Google 標示暫停營業";
  return CLOSURE_REASON[place.closure_flag?.level] || FREE_MAP_CLOSED_REASON[place.maybe_closed] || null;
}

/** Why a place does not fit the mode (empty array = it fits). */
export function mismatchReasons(place, mode, info) {
  const reasons = [];
  const price = pricePerPerson(place);
  if (mode === "cheap") {
    if (info.state === "closed") reasons.push("現在沒營業");
    else if (info.state === "closing_soon" && info.minsLeft < 20) reasons.push("快打烊了");
    if (price != null && price > 250) reasons.push("價位偏高");
  } else if (mode === "gathering") {
    if (place.basic_info && place.rating == null) reasons.push("沒有評分資料");
    else if (place.rating == null || place.rating < 4.2) reasons.push("評分未達 4.2");
    else if ((place.review_count ?? 0) < 100) reasons.push("評論數偏少");
    if (price != null && price < 300) reasons.push("偏平價");
    if (info.state === "closed") reasons.push("現在沒營業");
    else if (info.minsLeft != null && info.minsLeft < 120) reasons.push("2 小時內打烊");
  } else if (mode === "late_night") {
    if (info.state === "closed") reasons.push("現在沒營業");
    else if (info.minsLeft != null && info.minsLeft < 30) reasons.push("30 分鐘內打烊");
    else if (info.state === "unknown") reasons.push("營業時間不明");
  }
  return reasons;
}

/**
 * Rank places for a mode. Returns { matched, others } where each entry is
 * { place, info, reasons }. Data without ratings (OSM) can't be judged, so it is
 * all "matched" and sorted by distance.
 */
/** Normalise for matching: lower-case, no spaces, full-width letters/digits to half-width. */
function normName(s) {
  return String(s || "")
    .replace(/[！-～]/g, (c) => String.fromCharCode(c.charCodeAt(0) - 0xfee0))
    .toLowerCase()
    .replace(/\s+/g, "");
}

/** True when the name contains any of the keywords (case / width / spacing insensitive). */
export function matchesKeywords(name, keywords) {
  const n = normName(name);
  return (keywords || []).some((c) => {
    const k = normName(c);
    return k && n.includes(k);
  });
}

/** Metres you actually walk: the routed distance when known, else straight line x1.25. */
export function walkMetres(place) {
  return place.walk_m ?? Math.round((place.distance_m ?? 0) * 1.25);
}

export function rankPlaces(
  places,
  mode,
  mow,
  {
    hasGoogleData = true,
    personal = null,
    keyOf = null,
    maxWalkMin = null,
    extraHidden = [],
    openOnly = false,
  } = {}
) {
  const favorites = personal?.favorites || new Set();
  const eatenDays = personal?.eatenDays || new Map();
  const keyFor = (p) => (keyOf ? keyOf(p) : p.place_id);
  const listed = places.filter((p) => !isMarkedClosed(p, keyFor(p), personal?.notes));
  const rows = listed.map((place) => {
    const info = openInfo(place, mow);
    const reasons = hasGoogleData && mode !== "all" ? mismatchReasons(place, mode, info) : [];
    if (openOnly && info.state === "closed" && !reasons.includes("現在沒營業")) {
      reasons.push("現在沒營業");
    }
    // The search circle is straight-line, so some results take longer to walk to than chosen
    if (maxWalkMin != null && place.walk_min != null && place.walk_min > maxWalkMin) {
      reasons.push(`步行 ${place.walk_min} 分（超過 ${maxWalkMin} 分）`);
    }
    // Possibly-closed shops never rank as a match, whatever the mode
    const closure = closureReason(place);
    if (closure) reasons.unshift(closure);
    // Only names the user chose to hide (no built-in chain list)
    const chain = matchesKeywords(place.name, extraHidden);
    if (chain) reasons.unshift("你設定隱藏的店");
    const key = keyFor(place);
    if (personal?.notes?.[key]?.avoid) reasons.unshift(AVOID_REASON);
    const days = eatenDays.has(key) ? eatenDays.get(key) : null;
    return {
      place,
      info,
      reasons,
      hiddenChain: chain,
      favorite: favorites.has(key),
      eatenDaysAgo: days,
      // Ate there in the last week: still listed, just nudged down so the list varies
      eatenRecently: days != null && days < EATEN_RECENT_DAYS,
    };
  });

  // Personal nudges, in metres (distance sorts) or rating points (gathering)
  const personalMetres = (r) => (r.eatenRecently ? 400 : 0) - (r.favorite ? 120 : 0);
  const personalPoints = (r) => (r.eatenRecently ? -0.3 : 0) + (r.favorite ? 0.1 : 0);

  const byDistance = (a, b) => walkMetres(a.place) + personalMetres(a) - (walkMetres(b.place) + personalMetres(b));
  let sorter = byDistance;
  if (mode === "cheap" && hasGoogleData) {
    // Unknown price ranks a little behind known-cheap places at the same distance
    const cheapKey = (r) => walkMetres(r.place) + (pricePerPerson(r.place) == null ? 150 : 0) + personalMetres(r);
    sorter = (a, b) => cheapKey(a) - cheapKey(b);
  } else if (mode === "gathering" && hasGoogleData) {
    const groupBonus = (p) => (p.good_for_groups ? 0.15 : 0) + (p.reservable ? 0.1 : 0);
    const score = (r) =>
      (r.place.rating ?? 0) +
      groupBonus(r.place) +
      Math.min(Math.log10((r.place.review_count ?? 0) + 1), 4) * 0.05 +
      personalPoints(r);
    sorter = (a, b) => score(b) - score(a) || byDistance(a, b);
  }

  const matched = rows.filter((r) => !r.reasons.length).sort(sorter);
  const others = rows.filter((r) => r.reasons.length).sort(sorter);
  return { matched, others, markedClosed: places.length - listed.length };
}
