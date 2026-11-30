"""LP-96: paying online, a saga between Reservations and the Payment service.

    Reserve (Pay online) -> PAYMENT_PENDING: the stock is held, as for cash
    Pay -> Payment answers (synchronous, timeout, circuit breaker):
        succeeded            -> Reserved and marked Paid online
        declined / failed    -> Cancelled, the stock released; the customer
                                sees the reason and can try again or pay cash
        no answer (timeout,  -> Cancelled, the stock released, nothing
        Payment down)           confirmed; a refund is asked for in case the
                                charge went through after all
    Cancel a paid order (customer or restaurant) -> refund (compensation),
        right after the cancellation commits; shown as "Refunded".

Payment decides whether a payment succeeded; nothing else does. The LP-90
events (PaymentSucceeded, PaymentFailed, PaymentRefunded) are sent after the
decision and only make sure the matching notification exists.

The card number and CVC are passed straight to Payment and never stored or
logged here; the order keeps the last 4 digits and the transaction id.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from . import delivery_jobs, events, notifications
from . import payment_client as client
from .models import VISIBLE_STATUSES, Actor, Order, PaymentMethod, RefundState, Status, SyncState
from .orders import InvalidStatusChange, change_status

logger = logging.getLogger("reservations.payment")

UNAVAILABLE_TEXT = "Payment unavailable, try again or pay cash"
BATCH = 50


class PayRefused(Exception):
    """The order was not paid. code/detail (and extra) go into the answer."""

    def __init__(self, code, detail, http_status, **extra):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.http_status = http_status
        self.extra = extra

    @property
    def body(self):
        return {"code": self.code, "detail": self.detail, **self.extra}


@sensitive_variables("card")
def clean_card(card):
    card = card if isinstance(card, dict) else {}
    return {name: (card.get(name) if isinstance(card.get(name), str) else "").strip()[:32]
            for name in ("number", "expiry", "cvc")}


def _release_after_failure(order):
    """Put the food back on sale, as a customer cancellation does (LP-27):
    one release per item; RELEASE_PENDING stays for the timer if one got no
    answer."""
    from . import marketplace_client as market
    from .cancellation import _tell_marketplace
    from .checkout import item_ref

    return _tell_marketplace(order, SyncState.RELEASE_PENDING,
                             lambda line: market.release(item_ref(order, line.listing_id), line.listing_id))


@sensitive_variables("card")
def pay(ref, customer_user_id, card, now=None):
    """Pay one of the customer's Pay online orders. Returns the order (now
    Reserved and Paid online); raises PayRefused otherwise."""
    card = clean_card(card)
    outcome = None
    with transaction.atomic():
        order = (Order.objects.select_for_update()
                 .filter(reservation_ref=ref, customer_user_id=customer_user_id).first())
        if order is None or order.status not in VISIBLE_STATUSES:
            raise PayRefused("not_found", "No such order.", 404)
        if order.payment_method != PaymentMethod.ONLINE:
            raise PayRefused("not_online", "This order is paid in cash.", 409)
        if order.status == Status.CONFIRMED and order.paid_online_at is not None:
            return order  # a repeat: already paid
        if order.status != Status.PAYMENT_PENDING:
            raise PayRefused("not_awaiting_payment", "This order is no longer waiting for payment.", 409,
                             status=order.status)

        # Synchronous: the order stays locked until Payment answers.
        result, body = client.charge(order, card)
        moment = now or timezone.now()
        if result == client.INVALID:
            # Nothing charged; the order still waits, so the customer can fix it.
            raise PayRefused(body.get("code"), body.get("detail") or "Check your card details.", 400)
        if result == client.SUCCEEDED:
            Order.objects.filter(pk=order.pk).update(
                paid_online_at=moment, payment_transaction_id=body.get("transaction_id"),
                card_last4=str(body.get("card_last4") or "")[:4])
            order.paid_online_at = moment
            if order.is_delivery and not delivery_jobs.create_job_now(order):
                # LP-98: the restaurant (Delivery) could not take the order:
                # refund the card at once (compensation), cancel, release.
                outcome = _undo_paid_order(order, moment)
            else:
                order = change_status(order, Status.CONFIRMED, actor=Actor.CUSTOMER, reason="Paid online",
                                      expected_status=Status.PAYMENT_PENDING, now=moment)
                notifications.on_payment(order, "SUCCEEDED", moment)
                events.record_payment(order, events.PAYMENT_SUCCEEDED, moment)
        else:
            if result in (client.DECLINED, client.FAILED):
                message = (body or {}).get("failure_message") or "Card declined"
                outcome = PayRefused("payment_declined", f"{message}. Nothing was charged.", 402, reason=message)
            else:
                # Timeout, Payment down, circuit open or a fault: the outcome is
                # unknown, so nothing is confirmed. Ask for a refund afterwards
                # in case the charge went through.
                message = UNAVAILABLE_TEXT
                outcome = PayRefused("payment_unavailable", UNAVAILABLE_TEXT, 503)
                Order.objects.filter(pk=order.pk).update(refund_state=RefundState.REFUND_PENDING)
            Order.objects.filter(pk=order.pk).update(payment_failure=message[:200])
            order = change_status(order, Status.CANCELLED, actor=Actor.CUSTOMER,
                                  reason=f"Payment not completed: {message}"[:500],
                                  sync_state=SyncState.RELEASE_PENDING, expected_status=Status.PAYMENT_PENDING,
                                  now=moment)
            notifications.on_payment(order, "FAILED", moment)
            events.record_payment(order, events.PAYMENT_FAILED, moment)

    order = Order.objects.get(pk=order.pk)
    if outcome is not None:
        _release_after_failure(order)
        if order.refund_state == RefundState.REFUND_PENDING:
            refund_quietly(order.pk)
        raise outcome
    return Order.objects.get(pk=order.pk)


def _undo_paid_order(order, moment):
    """LP-98: the card was charged but the restaurant could not take the
    order. Refund synchronously (the timer retries if Payment did not
    answer), cancel the order and say so. The stock is released by pay()."""
    from .checkout import RESTAURANT_UNREACHABLE, RESTAURANT_UNREACHABLE_REASON

    result, body = client.refund(order.reservation_ref, RESTAURANT_UNREACHABLE_REASON)
    if result == client.DONE and body is not None:
        Order.objects.filter(pk=order.pk).update(refund_state=RefundState.REFUNDED, refunded_at=moment)
    else:
        Order.objects.filter(pk=order.pk).update(refund_state=RefundState.REFUND_PENDING)
    order = change_status(order, Status.CANCELLED, actor=Actor.CUSTOMER, reason=RESTAURANT_UNREACHABLE_REASON,
                          sync_state=SyncState.RELEASE_PENDING, expected_status=Status.PAYMENT_PENDING, now=moment)
    if result == client.DONE and body is not None:
        notifications.on_payment(order, "REFUNDED", moment)
        events.record_payment(order, events.PAYMENT_REFUNDED, moment)
    return PayRefused("restaurant_unreachable", RESTAURANT_UNREACHABLE, 409)


# --- Refunds (compensation) ---------------------------------------------------

def request_refund(order, moment):
    """Called by orders.change_status inside a cancellation's transaction for
    an order paid online: refund it right after the commit (synchronous, in
    the same request); the timer repeats it if Payment did not answer."""
    marked = Order.objects.filter(pk=order.pk, paid_online_at__isnull=False, refund_state="").update(
        refund_state=RefundState.REFUND_PENDING)
    if marked:
        pk = order.pk
        transaction.on_commit(lambda: refund_quietly(pk))


def refund(order_pk, now=None):
    """Ask Payment to refund one order. True once settled."""
    order = Order.objects.filter(pk=order_pk, refund_state=RefundState.REFUND_PENDING).first()
    if order is None:
        return False
    result, body = client.refund(order.reservation_ref, order.cancel_reason or "Order cancelled")
    moment = now or timezone.now()
    if result != client.DONE:
        Order.objects.filter(pk=order.pk).update(refund_attempts=F("refund_attempts") + 1)
        return False
    with transaction.atomic():
        if body is None:
            # Nothing was charged (a payment that never went through).
            Order.objects.filter(pk=order.pk, refund_state=RefundState.REFUND_PENDING).update(refund_state="")
            return True
        updated = Order.objects.filter(pk=order.pk, refund_state=RefundState.REFUND_PENDING).update(
            refund_state=RefundState.REFUNDED, refunded_at=moment)
        if updated:
            order = Order.objects.get(pk=order.pk)
            notifications.on_payment(order, "REFUNDED", moment)
            events.record_payment(order, events.PAYMENT_REFUNDED, moment)
    return True


def refund_quietly(order_pk):
    try:
        return refund(order_pk)
    except Exception:  # noqa: BLE001 - logged; the timer will try again
        logger.exception("Refunding failed; the timer job will retry.")
        return False


def retry_refunds(limit=BATCH):
    """Timer step: refunds Payment has not confirmed yet."""
    pending = Order.objects.filter(refund_state=RefundState.REFUND_PENDING).order_by("id")
    return sum(1 for pk in list(pending.values_list("pk", flat=True)[:limit]) if refund(pk))


def cancel_unpaid_orders(now=None, limit=BATCH):
    """Timer step: Pay online orders left on the payment page too long are
    cancelled and their food goes back on sale. Nothing was charged."""
    now = now or timezone.now()
    due = Order.objects.filter(status=Status.PAYMENT_PENDING,
                               created_at__lte=now - timedelta(minutes=settings.PAYMENT_PENDING_MINUTES))
    cancelled = 0
    for pk in list(due.order_by("id").values_list("pk", flat=True)[:limit]):
        try:
            order = change_status(Order(pk=pk), Status.CANCELLED, actor=Actor.CUSTOMER,
                                  reason="Payment not completed in time", sync_state=SyncState.RELEASE_PENDING,
                                  expected_status=Status.PAYMENT_PENDING, now=now)
        except InvalidStatusChange:
            continue
        _release_after_failure(order)
        cancelled += 1
    return cancelled
