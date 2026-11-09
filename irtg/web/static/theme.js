/* Theme: "light" | "dark" | "system" (default), saved in localStorage.
 * Loaded in <head> without `defer` so the right colours apply before first paint (no flash).
 * A separate file because the CSP forbids inline scripts. */
"use strict";
(function () {
  const KEY = "receipts-theme";
  const media = window.matchMedia("(prefers-color-scheme: light)");
  function stored() { try { return localStorage.getItem(KEY) || "system"; } catch { return "system"; } }
  function apply(choice) {
    const theme = choice === "system" ? (media.matches ? "light" : "dark") : choice;
    document.documentElement.dataset.theme = theme;
    document.documentElement.dataset.themeChoice = choice;
  }
  apply(stored());
  media.addEventListener("change", () => { if (stored() === "system") apply("system"); });
  window.receiptsTheme = {
    get: stored,
    set(choice) { try { localStorage.setItem(KEY, choice); } catch { /* private mode */ } apply(choice); },
  };
})();
