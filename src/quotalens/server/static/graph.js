// The values under the pointer on the graph: a line at the nearest read and every account's
// share at that time. The arrow keys move it when the graph has the focus.
(function () {
  "use strict";
  // V puts the graph alone on the page and back, as on a Grafana panel; Escape also goes back.
  document.addEventListener("keydown", function (event) {
    var zoom = document.querySelector(".graph-zoom");
    if (!zoom || zoom.closest("[inert]") || event.defaultPrevented || event.repeat) return;
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    var target = event.target;
    if (target.closest && target.closest("input, textarea, select, [contenteditable]")) return;
    var full = zoom.getAttribute("data-full") === "true";
    if (event.key === "v" || event.key === "V" || (full && event.key === "Escape")) {
      event.preventDefault();
      zoom.click();
    }
  });
  document.addEventListener("DOMContentLoaded", function () {
    var plot = document.querySelector("[data-graph]");
    if (!plot) return;
    var graph = JSON.parse(plot.getAttribute("data-graph"));
    var cross = plot.querySelector(".graph-cross");
    var tip = document.createElement("div");
    tip.className = "graph-tip";
    tip.hidden = true;
    plot.appendChild(tip);
    var clock = new Intl.DateTimeFormat(document.documentElement.lang, {
      timeZone: graph.zone, month: "short", day: "numeric", weekday: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23"
    });
    var times = [];
    // The values come as one list: the seconds since the one before and the percent, in turn.
    graph.series.forEach(function (s) {
      var time = 0, values = [];
      for (var i = 0; i < s.values.length; i += 2) {
        time += s.values[i];
        values.push([time, s.values[i + 1]]);
        times.push(time);
      }
      s.values = values;
    });
    times.sort(function (a, b) { return a - b; });
    var at = -1;
    // The tip's rows with their percents, and the percent at the pointer's height (null from the keys).
    var rows = [], pointer = null;
    // How close in pixels a line must pass to the pointer for its account to stand out.
    var NEAR_PX = 12;

    // The place of the entry nearest to a time in a list sorted by time.
    function nearest(list, time, of) {
      var low = 0, high = list.length - 1;
      while (low < high) {
        var middle = (low + high) >> 1;
        if (of(list[middle]) < time) low = middle + 1; else high = middle;
      }
      return low > 0 && time - of(list[low - 1]) < of(list[low]) - time ? low - 1 : low;
    }
    function add(parent, tag, name, text) {
      var el = document.createElement(tag);
      el.className = name;
      if (text) el.textContent = text;
      parent.appendChild(el);
      return el;
    }
    function hide() {
      at = -1;
      tip.hidden = true;
      cross.setAttribute("visibility", "hidden");
    }
    // The account whose line passes nearest the pointer, on a band; lines at the same percent all count.
    function mark() {
      var best = Infinity;
      rows.forEach(function (r) {
        r.away = pointer === null ? Infinity : Math.abs(r.value - pointer) / graph.top * plot.clientHeight;
        best = Math.min(best, r.away);
      });
      rows.forEach(function (r) { r.row.classList.toggle("graph-tip-near", best <= NEAR_PX && r.away === best); });
    }
    // Beside the line, on the side with more room, and never past the graph's edge.
    function put() {
      var place = (times[at] - graph.start) / (graph.end - graph.start);
      var width = plot.clientWidth, x = place * width;
      var left = place > 0.5 ? x - tip.offsetWidth - 12 : x + 12;
      tip.style.left = Math.max(0, Math.min(left, width - tip.offsetWidth)) + "px";
    }
    function show(index) {
      if (index === at) { mark(); put(); return; }
      at = index;
      var time = times[index];
      var place = (time - graph.start) / (graph.end - graph.start);
      cross.setAttribute("x1", place * 100 + "%");
      cross.setAttribute("x2", place * 100 + "%");
      cross.setAttribute("visibility", "visible");
      tip.textContent = "";
      rows = [];
      add(tip, "div", "graph-tip-time", clock.format(new Date(time * 1000)));
      graph.series.map(function (s) {
        return { series: s, value: s.values[nearest(s.values, time, function (v) { return v[0]; })] };
      }).filter(function (r) {
        return Math.abs(r.value[0] - time) <= graph.near;
      }).sort(function (a, b) {
        return b.value[1] - a.value[1];
      }).forEach(function (r) {
        var row = add(tip, "div", "graph-tip-row");
        var key = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        key.setAttribute("class", "graph-key");
        key.setAttribute("viewBox", "0 0 24 4");
        var line = document.createElementNS("http://www.w3.org/2000/svg", "path");
        line.setAttribute("class", r.series.color);
        line.setAttribute("d", "M2 2h20");
        key.appendChild(line);
        row.appendChild(key);
        add(row, "span", "graph-value", r.value[1] + "%");
        add(row, "span", "graph-name", r.series.name);
        add(row, "span", "graph-service", r.series.service);
        rows.push({ row: row, value: r.value[1] });
      });
      mark();
      tip.hidden = false;
      put();
    }
    // Whether a line is drawn at this time or close to it: half of a gap between lines stays empty.
    function drawn(time) {
      var before = -Infinity, after = Infinity;
      graph.series.forEach(function (s) {
        s.runs.forEach(function (run) {
          if (run[0] <= time) before = Math.max(before, Math.min(run[1], time));
          if (run[1] >= time) after = Math.min(after, Math.max(run[0], time));
        });
      });
      return Math.min(time - before, after - time) <= Math.min(graph.near, (after - before) / 4);
    }
    function follow(event) {
      var box = plot.getBoundingClientRect();
      var time = graph.start + (event.clientX - box.left) / box.width * (graph.end - graph.start);
      pointer = (1 - (event.clientY - box.top) / box.height) * graph.top;
      if (drawn(time)) show(nearest(times, time, function (t) { return t; })); else hide();
    }
    plot.addEventListener("pointermove", follow);
    plot.addEventListener("pointerdown", follow);
    plot.addEventListener("pointerleave", hide);
    plot.addEventListener("blur", hide);
    plot.addEventListener("keydown", function (event) {
      if (event.key === "Escape") {
        // On the larger graph Escape goes back at once; else it only takes the values away.
        if (!tip.hidden) { hide(); if (!document.querySelector(".graph-full")) event.stopPropagation(); }
        return;
      }
      var step = event.key === "ArrowLeft" ? -1 : event.key === "ArrowRight" ? 1 : 0;
      if (!step) return;
      event.preventDefault();
      // The keys have no height: no account stands out.
      pointer = null;
      if (at < 0) { show(times.length - 1); return; }
      // Accounts read in one round count as one step.
      var next = at;
      while (times[next + step] !== undefined && Math.abs(times[next] - times[at]) < 60) next += step;
      show(next);
    });
  });
})();
