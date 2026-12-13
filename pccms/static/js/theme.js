// Runs in <head> before first paint to avoid a light/dark flash.
(function () {
  try {
    var t = localStorage.getItem("pccms-theme");
    if (!t) t = window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", t);
  } catch (e) {
    document.documentElement.setAttribute("data-theme", "light");
  }
})();
