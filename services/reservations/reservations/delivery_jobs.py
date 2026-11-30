"""LP-94 / LP-98: getting delivery orders to the Delivery service.

LP-98: sending the order to the restaurant is synchronous and part of
placing it. Before an order becomes Reserved ("Order placed!"),
create_job_now() asks Delivery for the job (short timeout, LP-89 circuit
breaker) and waits for its answer:
- Delivery has the job: the order is placed;
- no answer or a refusal: nothing is placed. The caller releases the stock
  (and refunds a card payment). If the outcome was unknown (a timeout), the
  job is cancelled as a compensation, in case Delivery did create it.
There is no "send it later" path for creating jobs any more. Cancelling a
job (when an order is cancelled) is still retried by the timer until
Delivery agrees, because the order is already cancelled either way.
"""

import logging

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from . import delivery_client as client
from .models import DeliveryRequest, Order, Status

logger = logging.getLogger("reservations.delivery")

# Orders whose job Delivery should have: Reserved, or already Paid.
SENDABLE = (Status.CONFIRMED, Status.COLLECTED)
BATCH = 50


def job_payload(order, request):
    return {
        "order_ref": str(order.reservation_ref),
        "shop_id": order.shop_id,
        "branch_id": order.branch_id,
        "customer_user_id": order.customer_user_id,
        "address": request.address,
        "area": request.area,
        "phone": request.phone,
        "notes": request.notes,
        "fee": str(order.delivery_fee),
        "placed_at": order.created_at.isoformat(),
    }


def create_job_now(order, now=None):
    """LP-98: ask Delivery for this order's job before the order is placed.
    True only when Delivery confirmed it has the job."""
    request = DeliveryRequest.objects.filter(order_id=order.pk).first()
    if request is None:
        return False
    if request.job_created_at is not None:
        return True
    moment = now or timezone.now()
    result = client.create_job(job_payload(order, request))
    if result == client.DONE:
        DeliveryRequest.objects.filter(pk=request.pk, job_created_at__isnull=True).update(job_created_at=moment)
        return True
    DeliveryRequest.objects.filter(pk=request.pk).update(attempts=F("attempts") + 1, last_attempt_at=moment)
    if result == client.UNKNOWN:
        # Delivery may have created it after all: cancel it (the timer retries).
        DeliveryRequest.objects.filter(pk=request.pk, cancel_requested_at__isnull=True).update(
            cancel_requested_at=moment)
        cancel_job_quietly(order.pk)
    else:
        logger.error("Delivery refused the job for order %s; staff must look.", order.reservation_ref)
    return False


def send_job(order_pk, now=None):
    """True when Delivery has the job of this placed order (LP-95 steps
    check it before moving one). Since LP-98 every placed delivery order
    already has its job, so this only asks again if that was never confirmed."""
    order = Order.objects.filter(pk=order_pk).first()
    if order is None or order.status not in SENDABLE:
        return False
    return create_job_now(order, now)


def request_cancel(order, moment):
    """Called by orders.change_status inside the cancellation's transaction:
    the job must be cancelled too. Sent after the commit."""
    marked = DeliveryRequest.objects.filter(order_id=order.pk, cancel_requested_at__isnull=True).update(
        cancel_requested_at=moment)
    if marked:
        pk = order.pk
        transaction.on_commit(lambda: cancel_job_quietly(pk))


def cancel_job(order_pk, now=None):
    """Cancel the job in Delivery for a cancelled order. True once done."""
    request = DeliveryRequest.objects.select_related("order").filter(
        order_id=order_pk, cancel_requested_at__isnull=False).first()
    if request is None:
        return False
    if request.job_cancelled_at is not None:
        return True
    moment = now or timezone.now()
    result = client.cancel_job(request.order.reservation_ref, request.order.cancel_reason or "Order cancelled")
    if result == client.DONE:
        DeliveryRequest.objects.filter(pk=request.pk, job_cancelled_at__isnull=True).update(job_cancelled_at=moment)
        return True
    DeliveryRequest.objects.filter(pk=request.pk).update(attempts=F("attempts") + 1, last_attempt_at=moment)
    return False


def cancel_job_quietly(order_pk):
    try:
        return cancel_job(order_pk)
    except Exception:  # noqa: BLE001 - logged; the timer will try again
        logger.exception("Cancelling the delivery job failed; the timer job will retry.")
        return False


def sync_pending(limit=BATCH):
    """Timer step: cancellations Delivery has not confirmed yet. (Since LP-98
    jobs are never created later: an order is only placed once Delivery has
    its job.) Returns how many were completed."""
    uncancelled = DeliveryRequest.objects.filter(cancel_requested_at__isnull=False,
                                                 job_cancelled_at__isnull=True).order_by("id")
    return sum(1 for order_pk in list(uncancelled.values_list("order_id", flat=True)[:limit])
               if cancel_job(order_pk))
