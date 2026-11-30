// LP-95: refresh the delivery timeline on the order page every few seconds,
// without reloading the page. Stops once the order is delivered or cancelled.
(function () {
  var box = document.querySelector("[data-tracking-url]");
  if (!box || box.hasAttribute("data-finished")) return;
  var url = box.getAttribute("data-tracking-url");
  var EVERY_MS = 5000;

  function show(element, visible) {
    if (element) element.hidden = !visible;
  }

  function update(data) {
    (data.steps || []).forEach(function (step) {
      var item = box.querySelector('[data-step="' + step.step + '"]');
      if (!item) return;
      item.classList.toggle("tracking-step--done", !!step.done);
      item.classList.toggle("tracking-step--current", !!step.current);
      var time = item.querySelector("[data-step-time]");
      if (time) time.textContent = step.time || "";
    });
    var courier = box.querySelector("[data-courier]");
    show(courier, !!data.courier_name);
    if (data.courier_name) {
      courier.querySelector("[data-courier-name]").textContent = data.courier_name;
      var phone = courier.querySelector("[data-courier-phone]");
      phone.textContent = data.courier_phone;
      phone.href = "tel:" + (data.courier_phone || "").replace(/ /g, "");
    }
    var eta = box.querySelector("[data-eta]");
    show(eta, !!data.eta);
    if (data.eta) eta.querySelector("[data-eta-time]").textContent = data.eta;
    var badge = document.querySelector(".order-page__status .status-badge");
    if (badge && data.status_label) badge.textContent = data.status_label;
    show(document.querySelector("[data-delivery-cancel]"), !!data.can_cancel);
    show(document.querySelector("[data-delivery-too-late]"), !data.can_cancel && !data.finished);
    return !data.finished;
  }

  function poll() {
    fetch(url, {headers: {Accept: "application/json"}, credentials: "same-origin"})
      .then(function (response) { return response.ok ? response.json() : null; })
      .then(function (data) {
        if (data && !update(data)) return; // delivered or cancelled: stop
        setTimeout(poll, EVERY_MS);
      })
      .catch(function () { setTimeout(poll, EVERY_MS); });
  }

  setTimeout(poll, EVERY_MS);
})();
