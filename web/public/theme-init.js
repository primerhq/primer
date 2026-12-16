// Set the theme before first paint. Plain ES5, loaded as an external script
// (zero inline scripts: the /console-next CSP enforces script-src 'self').
(function () {
  var theme = null;
  try {
    var raw = window.localStorage.getItem("primer.tweaks");
    if (raw) theme = JSON.parse(raw).theme;
  } catch (e) {
    theme = null;
  }
  if (theme !== "light" && theme !== "dark") {
    var prefersLight =
      window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches;
    theme = prefersLight ? "light" : "dark";
  }
  document.documentElement.setAttribute("data-theme", theme);
})();