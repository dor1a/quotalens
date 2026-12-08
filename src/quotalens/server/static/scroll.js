// Every link and form loads the page anew, which starts at the top. This puts the page and the
// graph's list of accounts back where they were. Loaded at the end of the body without defer,
// before the new page is painted.
(function () {
  "use strict";
  var KEY = "quotalens-scroll";
  var AGE = 10000; // ms; after a longer way around, such as signing in, the page starts at the top
  var list = document.querySelector(".graph-list");

  window.addEventListener("pagehide", function () {
    try { sessionStorage.setItem(KEY, [Date.now(), window.scrollY, list ? list.scrollTop : 0].join(" ")); } catch (e) { /* stays at the top */ }
  });
  try {
    var left = (sessionStorage.getItem(KEY) || "").split(" ").map(Number);
    if (Date.now() - left[0] >= AGE) return;
    var entry = performance.getEntriesByType("navigation")[0];
    var type = entry ? entry.type : "navigate";
    // After a step back or forward, what was kept is from the page just left, not from this one.
    if (list && type !== "back_forward") list.scrollTop = left[2] || 0;
    // The browser itself puts the page back after a reload and a step back.
    if (type === "navigate") window.scrollTo(0, left[1]);
  } catch (e) { /* stays at the top */ }
})();
