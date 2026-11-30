"""LP-78: the customer's order page and "My orders".

Like Too Good To Go: after reserving, the customer always has a page to show
at the counter (the big pickup code), and can find every order later.

Orders come from the Reservations API, which only answers for the signed-in
customer's own orders. The restaurant's name, branch, pickup address and
phone were saved with the order at checkout (the README rule: the agreed
address never changes later), so the page works even when Marketplace is
down. Orders placed before LP-78 saved none of it: they show just the
restaurant and branch name, looked up once from Marketplace's public
restaurant API, and never a live address. This service never reads another
service's database.
"""

from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from . import services
from .account_views import authenticated_call, customer_required
from .browse_views import lebanon_time, pickup_window
from .ratings import MAX_COMMENT_LENGTH, own_rating_for_display
from .services import ServiceUnavailable

ORDERS_UNAVAILABLE = "Can't load your orders right now, please try again."
ACTIVE = "CONFIRMED"


def _money(value):
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0.00")


def _day(moment):
    return f"{moment:%a} {moment.day} {moment:%b}"


def _clock(moment):
    """24-hour, as on the rest of the site: "Thu 19 Nov, 19:15"."""
    return f"{_day(moment)}, {moment:%H:%M}" if moment else ""


def minutes_left(deadline, now=None):
    """Whole minutes until the deadline, or None once it has passed."""
    if deadline is None:
        return None
    seconds = (deadline - (now or timezone.now())).total_seconds()
    return int(seconds // 60) if seconds > 0 else None


def countdown_text(minutes):
    if minutes is None:
        return "Pick-up time has passed"
    if minutes < 60:
        return f"{minutes} min left"
    return f"{minutes // 60} h {minutes % 60} min left"


def order_for_display(order, place=None):
    """What the order pages show, from the Reservations API answer."""
    lines = order.get("lines") if isinstance(order.get("lines"), list) else []
    starts = [m for m in (lebanon_time(line.get("pickup_start")) for line in lines) if m]
    ends = [m for m in (lebanon_time(line.get("pickup_end")) for line in lines) if m]
    deadline = lebanon_time(order.get("pick_up_by"))
    created = lebanon_time(order.get("created_at"))
    active = order.get("status") == ACTIVE
    left = minutes_left(deadline) if active else None
    status_label = order.get("status_label") or ""
    if status_label == "Cancelled" and order.get("cancelled_by"):
        status_label = f"Cancelled by {order['cancelled_by'].lower()}"
    return {
        "ref": order.get("reservation_ref") or "",
        "pickup_code": order.get("pickup_code") or "",
        "status_label": status_label,
        "customer_phone": order.get("customer_phone", "") if active else "",
        "active": active,
        "items": [
            {"title": line.get("title") or "Food", "quantity": line.get("quantity") or 0,
             "unit_price": _money(line.get("unit_price")),
             "line_total": _money(line.get("unit_price")) * int(line.get("quantity") or 0)}
            for line in lines
        ],
        "items_summary": ", ".join(f"{line.get('quantity')} × {line.get('title') or 'Food'}" for line in lines),
        "total": _money(order.get("total_cash")),
        "pickup_window": pickup_window(min(starts), min(ends)) if starts and ends else "Unknown",
        "pick_up_by": _clock(deadline),
        "pick_up_by_time": f"{deadline:%H:%M}" if deadline else "",
        "pick_up_by_day": _day(deadline) if deadline else "",
        "deadline_iso": deadline.isoformat() if deadline else "",
        "time_passed": active and left is None,
        "countdown": countdown_text(left) if active else "",
        "date": _day(created) if created else "",
        # LP-79: the restaurant's reason, shown to the customer.
        "shop_cancel_reason": (order.get("cancel_reason") or "")
        if order.get("status") == "CANCELLED" and order.get("cancelled_by") == "Restaurant" else "",
        "shop_id": order.get("shop_id"),
        "place": place or {},
        # LP-94: delivery orders show where to and the fee (already in the total).
        **delivery_for_display(order),
        # LP-81: a Paid order can be rated once, within 7 days of paying.
        "paid": order.get("status") == "COLLECTED",
        "rating": own_rating_for_display(order.get("rating")),
        "can_rate": order.get("can_rate") is True,
        "rate_until": _clock(lebanon_time(order.get("rate_until"))) if order.get("can_rate") is True else "",
        "rating_known": "can_rate" in order,
        "max_comment_length": MAX_COMMENT_LENGTH,
    }


# LP-95: the delivery steps, in order, and when the customer may still cancel.
DELIVERY_STEPS = [("REQUESTED", "Waiting for the restaurant"), ("ACCEPTED", "Accepted"), ("PREPARING", "Preparing"),
                  ("OUT_FOR_DELIVERY", "Out for delivery"), ("DELIVERED", "Delivered")]
CUSTOMER_MAY_CANCEL = ("REQUESTED", "ACCEPTED")


def delivery_for_display(order):
    delivery = order.get("delivery") if isinstance(order.get("delivery"), dict) else None
    is_delivery = order.get("fulfilment") == "DELIVERY" and delivery is not None
    step = (order.get("delivery_step") or "REQUESTED") if is_delivery else ""
    return {
        "is_delivery": is_delivery,
        # LP-96: cash or paid online, and any refund.
        **payment_for_display(order),
        # LP-95: where the delivery is, and whether the customer may still cancel.
        "delivery_step": step,
        "delivery_step_label": dict(DELIVERY_STEPS).get(step, ""),
        "delivery_can_cancel": is_delivery and order.get("status") == ACTIVE and step in CUSTOMER_MAY_CANCEL,
        "delivery_fee": _money(order.get("delivery_fee")) if is_delivery else Decimal("0.00"),
        "items_total": _money(order.get("items_total")) if is_delivery else _money(order.get("total_cash")),
        "delivery": {key: delivery.get(key) or "" for key in ("address", "area", "phone", "notes")}
        if is_delivery else {},
    }


def payment_for_display(order):
    """LP-96: how the order is paid, as the pages show it."""
    paid_online = order.get("paid_online") is True
    refund = order.get("refund_state") or ""
    awaiting = order.get("status") == "PAYMENT_PENDING"
    if refund == "REFUNDED":
        label = "Refunded"
    elif refund == "REFUND_PENDING":
        label = "Refund pending"
    elif paid_online:
        label = "Paid online"
    else:
        label = ""
    return {"paid_online": paid_online, "card_last4": order.get("card_last4") or "",
            "awaiting_payment": awaiting, "payment_label": label, "refunded": refund == "REFUNDED",
            "payment_failure": order.get("payment_failure") or ""}


def _clock_time(value):
    moment = lebanon_time(value)
    return f"{moment:%H:%M}" if moment else ""


def tracking_for_display(order, tracking=None):
    """LP-95: the delivery timeline. The order (status, step) comes from
    Reservations; the time of each step, the courier and the estimated
    arrival from the Delivery service when it answered (without it, the
    steps still show, without times)."""
    tracking = tracking if isinstance(tracking, dict) else {}
    times = {item.get("step"): item.get("at") for item in tracking.get("steps") or [] if isinstance(item, dict)}
    keys = [key for key, _ in DELIVERY_STEPS]
    step = order.get("delivery_step") or "REQUESTED"
    current = keys.index(step) if step in keys else 0
    cancelled = order.get("status") == "CANCELLED"
    on_the_way = step in ("OUT_FOR_DELIVERY", "DELIVERED")
    open_ = order.get("status") == ACTIVE
    status_label = order.get("status_label") or ""
    if status_label == "Cancelled" and order.get("cancelled_by"):
        status_label = f"Cancelled by {order['cancelled_by'].lower()}"
    return {
        "status": order.get("status") or "",
        "status_label": status_label,
        "step": step,
        # LP-98: a cancelled order shows the steps it reached, then "Cancelled".
        "steps": [{"step": key, "label": label, "time": _clock_time(times.get(key)),
                   "done": not cancelled and index <= current, "current": not cancelled and index == current}
                  for index, (key, label) in enumerate(DELIVERY_STEPS) if not cancelled or index <= current]
        + ([{"step": "CANCELLED", "label": "Cancelled", "time": "", "done": True, "current": True}]
           if cancelled else []),
        "courier_name": (tracking.get("courier_name") or "") if on_the_way else "",
        "courier_phone": (tracking.get("courier_phone") or "") if on_the_way else "",
        "eta": _clock_time(tracking.get("estimated_arrival")) if open_ else "",
        "finished": not open_,
        "can_cancel": open_ and step in CUSTOMER_MAY_CANCEL,
    }


def _tracking_of(request, reservation_ref):
    """The Delivery service's tracking for the customer's order, or None."""
    try:
        status, data = authenticated_call(request, services.delivery_tracking, reservation_ref)
    except ServiceUnavailable:
        return None
    return data if status == 200 and isinstance(data, dict) else None


def _saved_place(order):
    return {
        "name": order.get("shop_name") or "",
        "branch": order.get("branch_name") or "",
        "address": order.get("pickup_address") or "",
        "phone": order.get("shop_phone") or "",
    }


def _place(order, cache):
    """Where to collect. Saved with the order; for orders placed before
    LP-78 only the names, looked up once (best effort, never an address)."""
    place = _saved_place(order)
    if place["name"]:
        return place
    shop_id = order.get("shop_id")
    if shop_id and shop_id not in cache:
        try:
            status, data = services.restaurant_page(shop_id)
        except ServiceUnavailable:
            status, data = None, None
        shop = data.get("shop") if status == 200 and isinstance(data, dict) else None
        cache[shop_id] = shop if isinstance(shop, dict) else None
    shop = cache.get(shop_id) or {}
    branches = shop.get("branches") if isinstance(shop.get("branches"), list) else []
    branch = next((b for b in branches if isinstance(b, dict) and b.get("id") == order.get("branch_id")), {})
    return {
        "name": shop.get("name") or "Restaurant",
        "branch": (branch.get("name") or "") if len(branches) > 1 else "",
        "address": "",
        "phone": "",
    }


def _unavailable(request, template, extra=None):
    return render(request, template, {"unavailable": ORDERS_UNAVAILABLE, **(extra or {})}, status=503)


@customer_required
def my_orders(request):
    template = "frontend/my_orders.html"
    try:
        status, data = authenticated_call(request, services.my_orders)
    except ServiceUnavailable:
        return _unavailable(request, template)
    if status != 200 or not isinstance(data, dict) or not isinstance(data.get("orders"), list):
        return _unavailable(request, template)

    cache = {}
    orders = [order_for_display(o, _place(o, cache)) for o in data["orders"] if isinstance(o, dict)]
    return render(request, template, {
        "active_orders": [o for o in orders if o["active"]],
        "past_orders": [o for o in orders if not o["active"]],
        "strikes": strikes_for_display(data.get("strikes")),
        "admin_block_until": _admin_block_until(data.get("admin_block")),
    })


def _admin_block_until(block):
    """LP-60: until when the admin blocked ordering, as shown, or ""."""
    until = lebanon_time(block.get("blocked_until")) if isinstance(block, dict) else None
    return _clock(until) if until else ""


def strikes_for_display(strikes):
    """LP-80: what the warning banner on My orders says, or None."""
    if not isinstance(strikes, dict):
        return None
    until = lebanon_time(strikes.get("blocked_until"))
    count = strikes.get("count") if isinstance(strikes.get("count"), int) else 0
    if until:
        return {"blocked": True, "count": count, "until": _clock(until)}
    if strikes.get("warning"):
        return {"blocked": False, "count": count, "block_at": strikes.get("block_at") or 3}
    return None


@customer_required
def order_detail(request, reservation_ref):
    template = "frontend/order_detail.html"
    try:
        status, data = authenticated_call(request, services.get_order, reservation_ref)
    except ServiceUnavailable:
        return _unavailable(request, template)
    if status == 404:
        return render(request, template, {"not_found": True}, status=404)
    if status != 200 or not isinstance(data, dict):
        return _unavailable(request, template)

    order = order_for_display(data, _place(data, {}))
    if order["is_delivery"]:
        # LP-95: the timeline; the page then refreshes it on its own.
        order["tracking"] = tracking_for_display(data, _tracking_of(request, reservation_ref))
    # LP-98: "Order placed!" right after placing (cash) or paying (card).
    return render(request, template, {"order": order, "placed": request.GET.get("placed") == "1" and order["active"]})


@customer_required
def order_tracking(request, reservation_ref):
    """LP-95: the delivery timeline as JSON, for the order page to refresh
    itself every few seconds without reloading."""
    try:
        status, data = authenticated_call(request, services.get_order, reservation_ref)
    except ServiceUnavailable:
        return JsonResponse({"detail": ORDERS_UNAVAILABLE}, status=503)
    if status == 404:
        return JsonResponse({"detail": "No such order."}, status=404)
    if status != 200 or not isinstance(data, dict) or data.get("fulfilment") != "DELIVERY":
        return JsonResponse({"detail": ORDERS_UNAVAILABLE}, status=503 if status != 200 else 404)
    return JsonResponse(tracking_for_display(data, _tracking_of(request, reservation_ref)))


# ---------------------------------------------------------------------------
# LP-96: the demo payment page.
# ---------------------------------------------------------------------------

PAY_TEMPLATE = "frontend/order_pay.html"
PAY_UNAVAILABLE = "Payment unavailable, try again or pay cash"
TEST_CARDS = [("4242 4242 4242 4242", "Payment succeeds"), ("4000 0000 0000 0002", "Card declined"),
              ("4000 0000 0000 9995", "Insufficient funds")]


def _awaiting_order(request, reservation_ref):
    """(order, response): the order if it is waiting for payment, otherwise
    the page to send the customer to instead."""
    try:
        status, data = authenticated_call(request, services.get_order, reservation_ref)
    except ServiceUnavailable:
        return None, _unavailable(request, PAY_TEMPLATE)
    if status == 404:
        return None, render(request, PAY_TEMPLATE, {"not_found": True}, status=404)
    if status != 200 or not isinstance(data, dict):
        return None, _unavailable(request, PAY_TEMPLATE)
    if data.get("status") != "PAYMENT_PENDING":
        return None, redirect("order-detail", reservation_ref=reservation_ref)
    return order_for_display(data, _place(data, {})), None


def _start_again_in_cart(request):
    """The cart is still there; the next Reserve is a new checkout."""
    from .cart import get_cart, new_attempt, save_cart

    cart = get_cart(request)
    if cart["lines"]:
        new_attempt(cart)
        save_cart(request, cart)


@customer_required
@sensitive_post_parameters("card_number", "card_expiry", "card_cvc")
@require_http_methods(["GET", "POST"])
def order_pay(request, reservation_ref):
    """LP-96: "Demo payment - no real card is charged". Pressing Pay sends the
    card to Reservations, which waits for the Payment service's answer. The
    card is never kept in the session or shown back on the page."""
    order, elsewhere = _awaiting_order(request, reservation_ref)
    if elsewhere is not None:
        return elsewhere
    context = {"order": order, "test_cards": TEST_CARDS}
    if request.method == "GET":
        return render(request, PAY_TEMPLATE, context)

    if request.POST.get("action") == "cash":
        # Pay cash instead: this unpaid order is cancelled (nothing was
        # charged) and the customer reserves again from the cart.
        try:
            authenticated_call(request, services.cancel_order, reservation_ref)
        except ServiceUnavailable:
            pass
        _start_again_in_cart(request)
        messages.info(request, "Nothing was charged. Choose Cash and press Reserve.")
        return redirect("cart")

    card = {"number": request.POST.get("card_number", "")[:32], "expiry": request.POST.get("card_expiry", "")[:8],
            "cvc": request.POST.get("card_cvc", "")[:8]}
    try:
        status, data = authenticated_call(request, services.pay_order, reservation_ref, card)
    except ServiceUnavailable:
        status, data = 503, None
    data = data if isinstance(data, dict) else {}
    if status == 200:
        from .cart import empty_cart, save_cart

        save_cart(request, empty_cart())
        from .cart import placed_url

        return redirect(placed_url(reservation_ref))
    if status == 400:
        # Not a test card, or a bad expiry or CVC: nothing charged, try again.
        return render(request, PAY_TEMPLATE, {**context, "error": data.get("detail") or "Check your card details."},
                      status=400)
    _start_again_in_cart(request)
    if status == 402:
        messages.error(request, f"{data.get('detail') or 'Card declined.'} Try again or choose cash.")
    elif status in (404, 409) and data.get("detail"):
        messages.error(request, data["detail"])
    else:
        messages.error(request, PAY_UNAVAILABLE)
    return redirect("cart")


CANCELLED = "Your order is cancelled. The food is back on sale for someone else."
# The outcome is unknown (the cancel may have gone through), so the page reloads
# the order and lets it say which.
CANCEL_UNAVAILABLE = "We couldn't confirm the cancellation. If your order still shows Reserved, please try again."


@customer_required
@require_POST
def order_cancel(request, reservation_ref):
    """LP-27: Reservations decides (your own order, still Reserved, before
    pick-up-by) and puts the food back on sale; this page only reports it."""
    try:
        status, data = authenticated_call(request, services.cancel_order, reservation_ref)
    except ServiceUnavailable:
        status, data = 503, None
    if status == 200:
        messages.success(request, CANCELLED)
    elif status in (404, 409) and isinstance(data, dict) and data.get("detail"):
        # Already cancelled, paid, expired, too late (with the shop's phone), or not yours.
        messages.error(request, data["detail"])
    else:
        messages.error(request, CANCEL_UNAVAILABLE)
    return redirect("order-detail", reservation_ref=reservation_ref)
