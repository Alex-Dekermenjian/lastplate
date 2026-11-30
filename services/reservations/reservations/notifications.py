"""LP-41: in-app notifications about a customer's orders.

Three things are told to the customer, never by email or push:
- the restaurant cancelled the order (with the reason it gave);
- the order expired (it was not picked up in time);
- there are 10 minutes (or fewer) left to pick it up, once per order.

The first two are created by on_status_change(), which orders.change_status
calls in the same transaction that writes the OrderEvent, so a notification
exists exactly when the status change does. The reminder is created by
remind_orders_close_to_deadline(), which the timer (expire_due_orders) runs.

notify() never creates the same notification twice: there is one row per order
and kind (a unique constraint), so a repeated timer run, two processes at once
or a retry all end with one row.
"""

import logging
import math
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from .models import Actor, Notification, NotificationKind, Order, Status

logger = logging.getLogger("reservations.notifications")

BEIRUT = ZoneInfo("Asia/Beirut")
# The reminder is sent once pick_up_by is this close.
REMINDER_MINUTES = 10


def _clock(moment):
    return timezone.localtime(moment, BEIRUT).strftime("%H:%M")


def _order_text(order):
    """"your order from Cedar Bakery", or "your order" for older orders."""
    return f"your order from {order.shop_name}" if order.shop_name else "your order"


def notify(order, kind, message, now=None):
    """Create the notification unless this order already has one of this kind.
    Returns True when a new one was created."""
    with transaction.atomic():
        _, created = Notification.objects.get_or_create(
            order=order, kind=kind,
            defaults={"customer_user_id": order.customer_user_id, "message": message,
                      "created_at": now or timezone.now()},
        )
    return created


def on_status_change(order, from_status, to_status, actor, reason, moment):
    """Called by orders.change_status inside its transaction, after the history
    row is written. Only orders the customer could see (they were Reserved)."""
    # LP-98: the order is placed (cash at once; card after its payment;
    # delivery once the restaurant's side has it).
    if to_status == Status.CONFIRMED and from_status in (Status.PROCESSING, Status.PAYMENT_PENDING):
        notify(order, NotificationKind.ORDER_PLACED,
               f"Order placed! We sent it to {order.shop_name or 'the restaurant'}.", moment)
        return
    if from_status != Status.CONFIRMED:
        return
    if to_status == Status.EXPIRED:
        text = _order_text(order)
        notify(order, NotificationKind.EXPIRED,
               f"{text[0].upper()}{text[1:]} expired because it was not picked up in time.", moment)
    elif to_status == Status.CANCELLED and actor == Actor.SHOP:
        message = f"{order.shop_name or 'The restaurant'} cancelled your order."
        if reason:
            message += f" Reason: {reason}."
        notify(order, NotificationKind.SHOP_CANCELLED, message, moment)


# LP-95: one notification per delivery step, with the wording the customer sees.
DELIVERY_STEP_KINDS = {
    "ACCEPTED": NotificationKind.DELIVERY_ACCEPTED,
    "PREPARING": NotificationKind.DELIVERY_PREPARING,
    "OUT_FOR_DELIVERY": NotificationKind.DELIVERY_ON_THE_WAY,
    "DELIVERED": NotificationKind.DELIVERY_DELIVERED,
}


def delivery_step_message(order, step, courier_name=""):
    """LP-98 wording, one per step."""
    shop = order.shop_name or "the restaurant"
    return {
        "ACCEPTED": f"Accepted by {shop}",
        "PREPARING": "Your food is being prepared",
        "OUT_FOR_DELIVERY": f"Out for delivery with {courier_name}" if courier_name else "Out for delivery",
        "DELIVERED": "Delivered. Enjoy!",
    }[str(step)]


def on_delivery_step(order, step, moment, courier_name=""):
    """Called by delivery_steps.advance inside its transaction, and again by
    the LP-90 consumer for the step's event: one row per order and step."""
    kind = DELIVERY_STEP_KINDS.get(str(step))
    if kind is None:
        return False
    return notify(order, kind, delivery_step_message(order, step, courier_name), moment)


# LP-96: one notification for each payment outcome.
PAYMENT_KINDS = {"SUCCEEDED": NotificationKind.PAYMENT_SUCCEEDED, "FAILED": NotificationKind.PAYMENT_FAILED,
                 "REFUNDED": NotificationKind.PAYMENT_REFUNDED}


def payment_message(order, outcome):
    total = f"${order.total_cash}"
    if outcome == "SUCCEEDED":
        return f"You paid {total} online for {_order_text(order)}."
    if outcome == "REFUNDED":
        return f"{total} was refunded for {_order_text(order)}."
    reason = order.payment_failure or "the payment did not go through"
    return f"Your payment for {_order_text(order)} did not go through ({reason}). Nothing was charged."


def on_payment(order, outcome, moment):
    """Inside the transaction that recorded the outcome, and again by the
    LP-90 consumer: one row per order and outcome."""
    kind = PAYMENT_KINDS.get(outcome)
    if kind is None:
        return False
    return notify(order, kind, payment_message(order, outcome), moment)


def remind_orders_close_to_deadline(now=None, limit=50):
    """The "10 minutes left" reminder: Reserved orders whose pick_up_by is
    within REMINDER_MINUTES and still in the future, once per order. Returns
    how many reminders were created. Never raises: it must not stop expiry."""
    now = now or timezone.now()
    try:
        due = (Order.objects.filter(status=Status.CONFIRMED, pick_up_by__gt=now,
                                    pick_up_by__lte=now + timedelta(minutes=REMINDER_MINUTES))
               # LP-94: delivery orders are not picked up, so no pickup reminder.
               .exclude(fulfilment="DELIVERY")
               .exclude(notifications__kind=NotificationKind.TEN_MINUTES_LEFT)
               .order_by("id")[:limit])
        created = 0
        for order in due:
            minutes = max(1, math.ceil((order.pick_up_by - now).total_seconds() / 60))
            unit = "minute" if minutes == 1 else "minutes"
            created += notify(
                order, NotificationKind.TEN_MINUTES_LEFT,
                f"{minutes} {unit} left to pick up {_order_text(order)}. Pick up by {_clock(order.pick_up_by)}.",
                now)
        return created
    except Exception:  # noqa: BLE001 - logged; the next run tries again
        logger.exception("Creating pick-up reminders failed; the next run will retry.")
        return 0
