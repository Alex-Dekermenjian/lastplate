// LP-94 / LP-98: the cart's checkout choices (Pickup or Delivery, Cash or online).
// - Delivery: show its fields (address, area, phone) and hide the contact
//   phone, so the phone is asked once.
// - The total's label and amount, and the line under Reserve, follow the
//   choices (cash at pickup, cash on delivery, or paid online now).
// Without JavaScript every field shows, and the server uses what was chosen.
(function () {
  var form = document.querySelector("form[action$='/cart/checkout/']");
  if (!form) return;
  var fields = document.querySelector("[data-delivery-fields]");
  var contactPhone = form.querySelector("[data-contact-phone]");
  var totalLine = document.querySelector("[data-total-line]");
  var help = document.querySelector("[data-pay-help]");
  var LABELS = {cash_pickup: "Total, paid in cash at pickup", cash_delivery: "Total, paid in cash on delivery",
                online: "Total, paid online now"};
  var HELP = {cash_pickup: "We hold the food for you; you pay in cash at pickup.",
              cash_delivery: "We send your order to the restaurant; you pay in cash on delivery.",
              online: "You pay on the next page; nothing to pay when you get your food."};

  function picked(name) {
    var input = form.querySelector("input[name=" + name + "]:checked");
    return input ? input.value : "";
  }

  function update() {
    var delivery = picked("fulfilment") === "DELIVERY";
    var online = picked("payment_method") === "ONLINE";
    if (fields) {
      fields.hidden = !delivery;
      ["delivery_address", "delivery_area", "delivery_phone"].forEach(function (name) {
        var input = fields.querySelector("[name=" + name + "]");
        if (input) input.required = delivery;
      });
    }
    if (contactPhone) contactPhone.hidden = delivery;
    var key = online ? "online" : (delivery ? "cash_delivery" : "cash_pickup");
    if (totalLine) {
      totalLine.querySelector("[data-total-label]").textContent = LABELS[key];
      var amount = delivery && totalLine.dataset.deliveryTotal ? totalLine.dataset.deliveryTotal
        : totalLine.dataset.pickupTotal;
      totalLine.querySelector("[data-total-amount]").textContent = "$" + amount;
    }
    if (help) help.textContent = HELP[key];
  }

  form.addEventListener("change", update);
  update();
})();
