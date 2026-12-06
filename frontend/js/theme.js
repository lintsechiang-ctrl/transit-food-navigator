// Light / dark theme. The choice ("auto" | "light" | "dark") is stored on this phone only;
// "auto" follows the system setting. index.html applies it before first paint (no flash);
// this module keeps it in sync when the system theme or the user's choice changes.

const THEME_KEY = "twtf_theme";
const media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

export const THEME_CHOICES = [
  { id: "auto", label: "🌗 跟隨系統" },
  { id: "light", label: "☀️ 淺色" },
  { id: "dark", label: "🌙 深色" },
];

export function getThemeChoice() {
  try {
    const v = localStorage.getItem(THEME_KEY);
    return v === "light" || v === "dark" ? v : "auto";
  } catch {
    return "auto";
  }
}

function resolvedTheme(choice) {
  if (choice === "light" || choice === "dark") return choice;
  return media && media.matches ? "dark" : "light";
}

export function applyTheme(choice = getThemeChoice()) {
  const theme = resolvedTheme(choice);
  document.documentElement.dataset.theme = theme;
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", theme === "dark" ? "#0f171b" : "#0b8f83");
}

export function setThemeChoice(choice) {
  try {
    localStorage.setItem(THEME_KEY, choice);
  } catch {
    /* not remembered: applies to this visit only */
  }
  applyTheme(choice);
}

export function initTheme() {
  applyTheme();
  media?.addEventListener?.("change", () => {
    if (getThemeChoice() === "auto") applyTheme("auto");
  });
}
