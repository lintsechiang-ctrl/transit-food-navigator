/**
 * "Pick a place" sheet shared by 設定家／公司 and the new-shop watch areas.
 *
 * Typing shows free (Photon) suggestions; 搜尋 / Enter runs the full search. Callers can
 * offer ready-made choices (current location, the current destination, the food anchor).
 * Resolves to { name, lat, lon } or null when the user closes it.
 */
import { apiFetch, escapeHtml, state } from "./api.js";

let seq = 0;

function ensureModal() {
  let modal = document.getElementById("place-picker-modal");
  if (modal) return modal;
  modal = document.createElement("div");
  modal.id = "place-picker-modal";
  modal.className = "modal-backdrop place-picker";
  modal.innerHTML = `
    <div class="modal-sheet" role="dialog" aria-modal="true" aria-labelledby="place-picker-title">
      <div class="modal-head">
        <div>
          <strong id="place-picker-title" style="font-size:17px;"></strong>
          <div id="place-picker-sub" class="meta-line"></div>
        </div>
        <button class="btn btn-soft btn-sm js-picker-close" type="button">✕ 關閉</button>
      </div>
      <div class="modal-body">
        <div class="search-box">
          <span aria-hidden="true">🔍</span>
          <input id="place-picker-input" type="search" autocomplete="off" />
          <button class="btn btn-primary btn-sm js-picker-search" type="button">搜尋</button>
        </div>
        <div id="place-picker-presets" class="place-picker-list"></div>
        <div id="place-picker-results" class="place-picker-list" aria-live="polite"></div>
      </div>
    </div>`;
  document.body.appendChild(modal);
  return modal;
}

function rowsHtml(items) {
  return items
    .map(
      (p, i) => `
      <button class="place-picker-row js-picker-pick" data-i="${i}" type="button">
        <span class="place-picker-name">${escapeHtml(p.icon || "📍")} ${escapeHtml(p.label || p.name)}</span>
        ${p.subtitle ? `<span class="place-picker-sub">${escapeHtml(p.subtitle)}</span>` : ""}
      </button>`
    )
    .join("");
}

/**
 * @param {{ title: string, subtitle?: string, placeholder?: string, initial?: string,
 *           presets?: Array<{name:string,lat:number,lon:number,label?:string,subtitle?:string,icon?:string}> }} opts
 */
export function pickPlace({ title, subtitle = "", placeholder = "輸入地址、站名或店名", initial = "", presets = [] }) {
  const modal = ensureModal();
  const input = modal.querySelector("#place-picker-input");
  const presetEl = modal.querySelector("#place-picker-presets");
  const resultsEl = modal.querySelector("#place-picker-results");
  modal.querySelector("#place-picker-title").textContent = title;
  modal.querySelector("#place-picker-sub").textContent = subtitle;
  input.placeholder = placeholder;
  input.value = initial;
  resultsEl.innerHTML = "";
  const usable = presets.filter((p) => p && Number.isFinite(p.lat) && Number.isFinite(p.lon));
  presetEl.innerHTML = rowsHtml(usable);

  return new Promise((resolve) => {
    let results = [];
    let timer = 0;
    let done = false;

    const finish = (value) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      observer.disconnect();
      modal.classList.remove("open");
      modal.querySelector(".js-picker-close").onclick = null;
      modal.onclick = null;
      input.oninput = null;
      input.onkeydown = null;
      modal.querySelector(".js-picker-search").onclick = null;
      presetEl.onclick = null;
      resultsEl.onclick = null;
      resolve(value);
    };
    // Closed some other way (e.g. the phone's back gesture): treat as cancel
    const observer = new MutationObserver(() => {
      if (!modal.classList.contains("open")) finish(null);
    });

    const search = async (autocomplete) => {
      const q = input.value.trim();
      if (q.length < 2) {
        resultsEl.innerHTML = "";
        return;
      }
      const mySeq = ++seq;
      if (!autocomplete) resultsEl.innerHTML = `<div class="meta-line">搜尋中…</div>`;
      try {
        const [suggestRes, geoRes] = await Promise.allSettled([
          apiFetch(`/api/bus/places/suggest?q=${encodeURIComponent(q)}`),
          apiFetch(
            `/api/geocode/search?q=${encodeURIComponent(q)}&lat=${state.userLat}&lon=${state.userLon}${autocomplete ? "&autocomplete=1" : ""}`
          ),
        ]);
        if (mySeq !== seq || done) return;
        const merged = [];
        const seen = new Set();
        const pushUnique = (item) => {
          const key = `${item.name}|${Math.round(item.lat * 200)}|${Math.round(item.lon * 200)}`;
          if (seen.has(key)) return;
          seen.add(key);
          merged.push(item);
        };
        if (suggestRes.status === "fulfilled") {
          for (const s of (suggestRes.value?.places || []).slice(0, 4)) {
            if (!Number.isFinite(s.lat) || !Number.isFinite(s.lon)) continue;
            pushUnique({
              icon: s.type === "mrt" ? "🚇" : "🚌",
              name: s.name,
              lat: s.lat,
              lon: s.lon,
              subtitle: s.subtitle || "",
            });
          }
        }
        if (geoRes.status === "fulfilled") {
          for (const g of (geoRes.value?.places || []).slice(0, 8)) {
            if (!Number.isFinite(g.lat) || !Number.isFinite(g.lon)) continue;
            pushUnique({
              icon: "📍",
              name: g.name,
              lat: g.lat,
              lon: g.lon,
              subtitle: g.address || "",
            });
          }
        }
        results = merged.slice(0, 8);
        resultsEl.innerHTML = results.length
          ? rowsHtml(results)
          : `<div class="meta-line">${autocomplete ? "按「搜尋」找更多結果" : "找不到這個地點，換個寫法試試（例：捷運市政府站、松仁路 100 號）"}</div>`;
      } catch (err) {
        if (mySeq !== seq || done) return;
        resultsEl.innerHTML = `<div class="meta-line">${escapeHtml(err.message || "搜尋失敗，請稍後再試")}</div>`;
      }
    };

    input.oninput = () => {
      clearTimeout(timer);
      timer = setTimeout(() => search(true), 350);
    };
    input.onkeydown = (e) => {
      if (e.key === "Enter") {
        clearTimeout(timer);
        search(false);
      }
    };
    modal.querySelector(".js-picker-search").onclick = () => {
      clearTimeout(timer);
      search(false);
    };
    presetEl.onclick = (e) => {
      const btn = e.target.closest(".js-picker-pick");
      if (btn) finish(usable[Number(btn.dataset.i)]);
    };
    resultsEl.onclick = (e) => {
      const btn = e.target.closest(".js-picker-pick");
      if (btn) finish(results[Number(btn.dataset.i)]);
    };
    modal.querySelector(".js-picker-close").onclick = () => finish(null);
    modal.onclick = (e) => {
      if (e.target === modal) finish(null);
    };

    modal.classList.add("open");
    observer.observe(modal, { attributes: true, attributeFilter: ["class"] });
    if (initial) search(true);
    setTimeout(() => input.focus(), 50);
  });
}

/** "目前位置" as a picker choice, or nothing when only the default location is known. */
export function currentLocationPreset(isDefault) {
  if (isDefault || !Number.isFinite(state.userLat)) return null;
  return { icon: "📍", name: "目前位置", label: "用我現在的位置", lat: state.userLat, lon: state.userLon };
}
