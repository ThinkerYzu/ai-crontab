// The tab must notice unread notifications while the reader is elsewhere.
// Keep this independent of page refreshes: forms and finished run pages need
// the indicator too, and background tabs deliberately stop the live-view poll.
(function () {
  "use strict";

  var icon = document.getElementById("favicon");
  if (!icon) {
    return;
  }
  var inFlight = false;

  function update() {
    if (inFlight) {
      return;
    }
    inFlight = true;
    fetch("/api/inbox-state", {
      cache: "no-store",
      headers: { Accept: "application/json" },
    }).then(function (reply) {
      if (!reply.ok) {
        throw new Error(reply.status);
      }
      return reply.json();
    }).then(function (state) {
      var href = state.unread > 0
        ? "/static/favicon-unread.svg" : "/static/favicon.svg";
      if (icon.getAttribute("href") !== href) {
        icon.setAttribute("href", href);
      }
    }).catch(function () {
      // Preserve the last known state during a restart; the next poll retries.
    }).finally(function () {
      inFlight = false;
    });
  }

  // Poll hidden tabs too. Browsers may throttle their timers; focusing a tab
  // catches it up immediately without discarding anything the reader typed.
  setInterval(update, 15000);
  window.addEventListener("focus", update);
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) {
      update();
    }
  });
  update();
})();
