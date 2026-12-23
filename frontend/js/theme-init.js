// Apply the saved light/dark choice before first paint (full logic in js/theme.js)
(function () {
  var c = "auto";
  try {
    c = localStorage.getItem("twtf_theme") || "auto";
  } catch (e) {}
  var dark =
    c === "dark" ||
    (c !== "light" &&
      window.matchMedia &&
      window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  var meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", dark ? "#0a0b0d" : "#f4f4f2");
})();
