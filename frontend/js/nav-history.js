/**
 * Phone back gesture / back button inside the installed app.
 *
 * Tabs, panels and detail pages never changed the URL, so the first "back" left the
 * page and Android closed the PWA. We keep one spare history entry ("guard") and use
 * each back press to undo the most recent thing on screen instead:
 *   open panel -> route/station detail page -> previous tab -> home tab.
 * On the home tab the first back only shows a hint; a second one within a few
 * seconds really leaves.
 */
import { showToast } from "./api.js";

const HOME_TAB = "map";
const EXIT_WINDOW_MS = 2500;

const isShown = (el) => !!el && el.style.display !== "none" && getComputedStyle(el).display !== "none";
const activeTab = () => document.querySelector(".nav-btn.active")?.dataset.tab || HOME_TAB;

/** Things a back press closes, topmost first. The PIN screen can't be dismissed. */
const LAYERS = [
  {
    // Several sheets can be stacked (e.g. a place picker over the new-shop panel): close the top one
    isOpen: () => [...document.querySelectorAll(".modal-backdrop.open:not(#pin-modal)")].pop() || null,
    close: (el) => el.classList.remove("open"),
  },
  {
    isOpen: () => (activeTab() === "bus" && isShown(document.getElementById("bus-back-btn")) ? document.getElementById("bus-back-btn") : null),
    close: (btn) => btn.click(),
  },
  {
    isOpen: () => (activeTab() === "mrt" && isShown(document.getElementById("mrt-back-btn")) ? document.getElementById("mrt-back-btn") : null),
    close: (btn) => btn.click(),
  },
];

let tabTrail = [];
let guardArmed = false;
let exitHintUntil = 0;
let rearmTimer = 0;

function armGuard() {
  if (guardArmed) return;
  history.pushState({ twtfGuard: true }, "");
  guardArmed = true;
}

/** Call whenever the user moves to a tab, so back can return to where they were. */
export function noteTabChange(from, to) {
  if (!from || from === to) return;
  tabTrail = tabTrail.filter((t) => t !== to);
  tabTrail.push(from);
  if (tabTrail.length > 10) tabTrail.shift();
}

export function initBackNavigation({ switchTab }) {
  if (!window.history?.pushState) return;
  history.replaceState({ twtfBase: true }, "");
  armGuard();

  window.addEventListener("popstate", () => {
    guardArmed = false; // the browser just consumed the guard entry
    clearTimeout(rearmTimer);

    if (document.getElementById("pin-modal")?.classList.contains("open")) {
      armGuard();
      return;
    }
    for (const layer of LAYERS) {
      const el = layer.isOpen();
      if (el) {
        layer.close(el);
        armGuard();
        return;
      }
    }
    const current = activeTab();
    if (current !== HOME_TAB || tabTrail.length) {
      let prev = tabTrail.pop();
      while (prev === current) prev = tabTrail.pop();
      switchTab(prev || HOME_TAB, { fromBack: true });
      armGuard();
      return;
    }
    if (Date.now() < exitHintUntil) return; // second back on home: let the app close
    exitHintUntil = Date.now() + EXIT_WINDOW_MS;
    showToast("再滑一次返回即可離開");
    // Not re-armed yet, so the next back really exits; after the window, protect again
    rearmTimer = setTimeout(armGuard, EXIT_WINDOW_MS);
  });
}
