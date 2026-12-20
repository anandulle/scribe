/*
 * cron.js - "09:00 in India" -> the UTC cron line GitHub Actions needs. A port of cloud.cron_for and
 * cloud.patch_workflow (src/scribe/cloud.py); tests/test_app_static.py checks both give the same answers.
 *
 * GitHub's cron is always UTC and has no daylight saving, so the offset used is the one in force on `now`.
 */
(function (root) {
  "use strict";

  var DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
  var CRON_DAYS = { mon: 1, tue: 2, wed: 3, thu: 4, fri: 5, sat: 6, sun: 0 };

  function pad2(n) { return (n < 10 ? "0" : "") + n; }

  function validTimezone(tz) {
    if (typeof tz !== "string" || !tz.trim()) { return false; }
    try { new Intl.DateTimeFormat("en-US", { timeZone: tz }); return true; } catch (e) { return false; }
  }

  // The wall-clock fields of an instant (ms since 1970) in a timezone.
  function wall(ms, tz) {
    var f = new Intl.DateTimeFormat("en-US", {
      timeZone: tz, hourCycle: "h23", year: "numeric", month: "numeric", day: "numeric",
      hour: "numeric", minute: "numeric", second: "numeric"
    });
    var o = {};
    f.formatToParts(new Date(ms)).forEach(function (p) { o[p.type] = parseInt(p.value, 10); });
    o.hour = o.hour % 24;
    return o;
  }

  // How far ahead of UTC the timezone is at that instant, in ms.
  function offsetMs(ms, tz) {
    var w = wall(ms, tz);
    return Date.UTC(w.year, w.month - 1, w.day, w.hour, w.minute, w.second) - Math.floor(ms / 1000) * 1000;
  }

  /*
   * cronFor("09:00", "Asia/Kolkata", ["mon","tue"], now) -> { cron: "30 3 * * 1,2", words: "..." }
   * Throws an Error with a plain-words message for a bad time, timezone or an empty day list.
   */
  function cronFor(timeText, tz, days, now) {
    var m = /^\s*(\d{1,2}):(\d{2})\s*$/.exec(timeText || "");
    if (!m || +m[1] > 23 || +m[2] > 59) {
      throw new Error("The daily time must look like 09:00 (24-hour clock).");
    }
    if (!validTimezone(tz)) {
      throw new Error("I don't know the timezone '" + tz + "'. Use a name like Asia/Kolkata or Europe/London.");
    }
    var wanted = (days || []).map(function (d) { return String(d).toLowerCase().slice(0, 3); });
    var chosen = DAYS.filter(function (d) { return wanted.indexOf(d) >= 0; });
    if (!chosen.length) { throw new Error("Pick at least one day of the week."); }

    var instant = (now instanceof Date ? now : new Date(now === undefined ? Date.now() : now)).getTime();
    var today = wall(instant, tz);                                   // today's date where the user lives
    var hh = +m[1], mm = +m[2];
    var guess = Date.UTC(today.year, today.month - 1, today.day, hh, mm, 0);
    var utcMs = guess - offsetMs(guess, tz);
    utcMs = guess - offsetMs(utcMs, tz);                             // second pass settles daylight-saving edges
    var u = new Date(utcMs);
    var shift = Math.round((Date.UTC(u.getUTCFullYear(), u.getUTCMonth(), u.getUTCDate()) -
                            Date.UTC(today.year, today.month - 1, today.day)) / 86400000);

    var seen = {};
    chosen.forEach(function (d) { seen[(((CRON_DAYS[d] + shift) % 7) + 7) % 7] = true; });
    var utcDays = Object.keys(seen).map(Number).sort(function (a, b) { return a - b; });
    var dow = utcDays.length === 7 ? "*" : utcDays.join(",");
    var names = chosen.length < 7
      ? chosen.map(function (d) { return d.charAt(0).toUpperCase() + d.slice(1); }).join(", ")
      : "every day";
    return {
      cron: u.getUTCMinutes() + " " + u.getUTCHours() + " * * " + dow,
      words: names + " at " + pad2(hh) + ":" + m[2] + " (" + tz + ") = " +
             pad2(u.getUTCHours()) + ":" + pad2(u.getUTCMinutes()) + " UTC"
    };
  }

  // The workflow text with its (first) cron line replaced; throws when there is none.
  function patchWorkflow(text, cron) {
    var re = /(-\s*cron:\s*)"[^"]*"/;
    if (!re.test(text)) { throw new Error("The workflow file has no schedule line I can change."); }
    return text.replace(re, function (_all, head) { return head + '"' + cron + '"'; });
  }

  // The cron line of a workflow file, or "".
  function readCron(text) {
    var m = /-\s*cron:\s*"([^"]*)"/.exec(text || "");
    return m ? m[1] : "";
  }

  var api = { cronFor: cronFor, patchWorkflow: patchWorkflow, readCron: readCron, validTimezone: validTimezone,
              DAYS: DAYS };
  root.ScribeCron = api;
  if (typeof module !== "undefined" && module.exports) { module.exports = api; }
})(typeof window !== "undefined" ? window : this);
