// Loads the page again every minute, and counts down to the next read of the accounts at the foot.
// While the graph shows values the load waits, so that they do not vanish under the pointer, but not
// once the pointer and the keys have been still for 5 minutes. Without scripts the page has a meta
// refresh instead.
(function () {
  "use strict";
  var EVERY = 60 * 1000, STILL = 5 * 60 * 1000; // ms
  var opened = Date.now(), due = opened + EVERY, moved = opened;
  var count = document.querySelector("[data-left]");

  function draw(now) {
    var left = Math.max(0, count.getAttribute("data-left") - Math.floor((now - opened) / 1000));
    var text = Math.floor(left / 60) + ":" + String(left % 60).padStart(2, "0");
    count.textContent = count.getAttribute("data-label").replace("{time}", text);
  }
  ["pointermove", "pointerdown", "keydown"].forEach(function (name) {
    document.addEventListener(name, function () { moved = Date.now(); }, { passive: true });
  });
  setInterval(function () {
    var now = Date.now();
    if (count) draw(now);
    if (now < due) return;
    if (document.querySelector(".graph-tip:not([hidden])") && now - moved < STILL) return;
    due = now + EVERY; // a load that takes longer than a second is not started anew
    location.reload();
  }, 1000);
})();
