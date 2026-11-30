"""LP-95: the restaurant moves a delivery order forward, step by step.

    Waiting for the restaurant -> Accepted -> Preparing
        -> Out for delivery (courier name and phone) -> Delivered (Paid)

The Delivery service owns the job and the time of each step; Reservations
owns the order. One step, under the order's row lock:
1. the order is this restaurant's, a delivery, still Reserved, and the step
   is exactly the next one (steps only move forward, one at a time);
2. Delivery has the job (sent now if the LP-94 timer had not yet);
3. Delivery moves the job (synchronous, short timeout, circuit breaker);
   its refusals (courier missing, out of order) are shown as they are;
4. in the same transaction as the order's copy of the step: one history row,
   one in-app notification and one LP-90 outbox event. Delivered also marks
   the order Paid (cash on delivery), which consumes the stock later exactly
   as a pickup payment does.

Repeating a step that already happened answers the same and creates nothing
new, so a double click or a retry never makes a second notification.
"""

from django.db import transaction
from django.utils import timezone

from . import delivery_client as client
from . import delivery_jobs, events, notifications
from .models import DELIVERY_STEPS, VISIBLE_STATUSES, Actor, DeliveryStep, Order, OrderEvent, Status, SyncState
from .orders import change_status

# The step each one leads to.
NEXT = {step: DELIVERY_STEPS[index + 1] for index, step in enumerate(DELIVERY_STEPS[:-1])}
REFUSED_BY_STATUS = {
    Status.CANCELLED: ("already_cancelled", "This order is cancelled."),
    Status.COLLECTED: ("already_paid", "This order was already delivered and paid."),
    Status.EXPIRED: ("expired", "This order has expired."),
    Status.PAYMENT_PENDING: ("awaiting_payment", "This order is not paid yet."),
}
UNAVAILABLE = "We can't reach the delivery service right now. Please try again."


class StepRefused(Exception):
    """Nothing changed. code/detail (and extra) go into the API answer."""

    def __init__(self, code, detail, http_status, **extra):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.http_status = http_status
        self.extra = extra

    @property
    def body(self):
        return {"code": self.code, "detail": self.detail, **self.extra}


def advance(ref, shop, step, courier_name="", courier_phone="", now=None):
    """Move one of the shop's delivery orders to `step`. Returns the order;
    raises StepRefused. `shop` is the operator's own shop from Marketplace."""
    if step not in [choice.value for choice in DELIVERY_STEPS[1:]]:
        raise StepRefused("invalid_request", "step must be ACCEPTED, PREPARING, OUT_FOR_DELIVERY or DELIVERED.", 400)
    step = DeliveryStep(step)
    with transaction.atomic():
        order = (Order.objects.select_for_update()
                 .filter(reservation_ref=ref, shop_id=shop["id"],
                         branch_id__in=[branch["id"] for branch in shop["branches"]]).first())
        if order is None or order.status not in VISIBLE_STATUSES:
            raise StepRefused("not_found", "No such order.", 404)
        if not order.is_delivery:
            raise StepRefused("not_delivery", "This is a pickup order.", 409)
        if order.delivery_step == step:
            return order  # a repeat: nothing new happens
        if order.status != Status.CONFIRMED:
            code, detail = REFUSED_BY_STATUS[Status(order.status)]
            raise StepRefused(code, detail, 409, status=order.status)
        if order.sync_state != SyncState.SYNCED:
            raise StepRefused("not_synced", "This order is still being confirmed. Please try again.", 409)
        current = DeliveryStep(order.delivery_step or DeliveryStep.REQUESTED)
        if NEXT.get(current) != step:
            following = NEXT.get(current)
            raise StepRefused("steps_only_forward",
                              f"This order is {current.label.lower()}; the next step is "
                              f"{following.label.lower() if following else 'none'}.", 409,
                              delivery_step=current.value)

        if not delivery_jobs.send_job(order.pk):
            raise StepRefused("delivery_unavailable", UNAVAILABLE, 503)
        result, body = client.advance_job(order.reservation_ref, step.value, courier_name, courier_phone)
        if result == client.REFUSED:
            raise StepRefused(body.get("code"), body.get("detail") or "The delivery service refused this step.",
                              400 if body.get("code") == "courier_required" else 409)
        if result != client.DONE:
            raise StepRefused("delivery_unavailable", UNAVAILABLE, 503)

        moment = now or timezone.now()
        order.delivery_step = step
        order.save(update_fields=["delivery_step"])
        OrderEvent.objects.create(order=order, from_status=Status.CONFIRMED, to_status=Status.CONFIRMED,
                                  actor=Actor.SHOP, reason=f"Delivery: {step.label}", created_at=moment)
        notifications.on_delivery_step(order, step, moment, courier_name=courier_name.strip())
        events.record_delivery_step(order, step, moment)
        if step == DeliveryStep.DELIVERED:
            order = change_status(order, Status.COLLECTED, actor=Actor.SHOP, sync_state=SyncState.CONSUME_PENDING,
                                  expected_status=Status.CONFIRMED, now=moment,
                                  reason="Delivered" if order.paid_online_at else "Delivered, cash received")
    return order
