// Loads an account window again once its job has moved on. It asks for the job's mark and
// leaves the page alone while that stays the same, so a code being pasted is not lost.
(function () {
  "use strict";
  var el = document.querySelector("[data-job-mark]");
  if (!el) return;
  var mark = el.getAttribute("data-job-mark");

  function again() { setTimeout(look, 1500); }
  function look() {
    fetch("/accounts/job/mark", { cache: "no-store", redirect: "manual" }).then(function (r) {
      return r.ok ? r.text() : "gone";
    }).then(function (now) {
      if (now.trim() === mark) again();
      else location.replace("/accounts/job" + location.search);
    }, again);
  }
  again();
})();
