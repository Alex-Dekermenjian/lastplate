/* LP-69: the offers list updates itself.
 *
 * Every 10 seconds the page asks the server for itself again (same address,
 * so the same search) and swaps in the new "offers" block if it changed. So
 * a unit being reserved, an offer selling out, a new offer, or a pickup
 * window ending shows up without reloading. The server decides what is
 * listed; nothing is worked out here.
 *
 * - Nothing is refreshed while the tab is hidden; it catches up when the tab
 *   is shown again.
 * - If a refresh fails, the cards on the page stay as they are and the next
 *   try is in 10 seconds.
 * - The search form is outside the block, so what someone is typing is kept.
 */
(function () {
  "use strict";
  var block = document.querySelector("[data-offers-live]");
  if (!block || !window.fetch || !window.DOMParser) return;

  var seconds = parseInt(block.getAttribute("data-refresh-seconds"), 10);
  var interval = (seconds > 0 ? seconds : 10) * 1000;
  var pending = false;

  function sameAs(a, b) { return a.trim() === b.trim(); }

  async function refresh() {
    if (pending || document.hidden) return;
    var current = document.querySelector("[data-offers-live]");
    if (!current) return;
    // Don't swap a card while someone is using it (for example peeking at a photo).
    if (current.querySelector("[data-peek][data-busy]")) return;
    pending = true;
    try {
      var response = await fetch(window.location.href, {
        credentials: "same-origin",
        cache: "no-store",
        headers: { "X-Requested-With": "offers-refresh" },
      });
      if (!response.ok || response.redirected) return;
      var page = new DOMParser().parseFromString(await response.text(), "text/html");
      var fresh = page.querySelector("[data-offers-live]");
      if (!fresh || sameAs(fresh.innerHTML, current.innerHTML)) return;
      current.innerHTML = fresh.innerHTML;
      document.dispatchEvent(new CustomEvent("lastplate:offers-updated"));
    } catch (error) {
      // Keep what is on the page; try again at the next tick.
    } finally {
      pending = false;
    }
  }

  setInterval(refresh, interval);
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) refresh();
  });
})();
