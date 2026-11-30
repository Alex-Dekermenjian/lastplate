// LP-94: on the cart, show the delivery fields only when Delivery is chosen.
// Without JavaScript they are always shown, and ignored for pickup.
(function () {
  var choice = document.querySelector("[data-fulfilment]");
  var fields = document.querySelector("[data-delivery-fields]");
  if (!choice || !fields) return;

  function update() {
    var picked = choice.querySelector("input[name=fulfilment]:checked");
    var delivery = picked && picked.value === "DELIVERY";
    fields.hidden = !delivery;
    ["delivery_address", "delivery_area", "delivery_phone"].forEach(function (name) {
      var input = fields.querySelector("[name=" + name + "]");
      if (input) input.required = delivery;
    });
  }

  choice.addEventListener("change", update);
  update();
})();
