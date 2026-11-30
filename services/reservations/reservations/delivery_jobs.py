"""LP-94: getting delivery orders to the Delivery service.

The saga step after checkout, for an order the customer wants delivered:

1. Checkout saves the order (with its DeliveryRequest: address, area, phone,
   notes) and holds the stock exactly as for pickup. Nothing waits for
   Delivery before that.
2. Once the order is Reserved, send_job() asks Delivery to create the job,
   synchronously with a short timeout (delivery_client). Delivery answers
   with the job: job_created_at is set.
3. No answer (Delivery down or slow): the order stays Reserved and the
   request stays unsent. The timer job (run_timers, every minute) sends it
   again until Delivery answers; Delivery's create is idempotent by
   order_ref, so a lost answer never makes two jobs.
4. Compensation: when the order is cancelled (by anyone), the same
   transaction marks cancel_requested_at; after the commit the job is
   cancelled in Delivery, and the timer repeats that until Delivery agrees.
   A job that was never created is simply never sent.
"""

import logging

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from . import delivery_client as client
from .models import DeliveryRequest, Status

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


def send_job(order_pk, now=None):
    """Ask Delivery for the job of one order, once it is due. True when
    Delivery has it (now or already)."""
    request = DeliveryRequest.objects.select_related("order").filter(order_id=order_pk).first()
    if request is None or request.cancel_requested_at is not None:
        return False
    if request.job_created_at is not None:
        return True
    order = request.order
    if order.status not in SENDABLE:
        return False
    moment = now or timezone.now()
    result = client.create_job(job_payload(order, request))
    if result == client.DONE:
        DeliveryRequest.objects.filter(pk=request.pk, job_created_at__isnull=True).update(job_created_at=moment)
        return True
    DeliveryRequest.objects.filter(pk=request.pk).update(attempts=F("attempts") + 1, last_attempt_at=moment)
    if result == client.FAULT:
        logger.error("Delivery refused the job for order %s; staff must look.", order.reservation_ref)
    return False


def send_job_quietly(order):
    """After checkout: never raises, so placing an order never fails because
    of Delivery. The timer retries what this could not send."""
    try:
        return send_job(order.pk)
    except Exception:  # noqa: BLE001 - logged; the timer will try again
        logger.exception("Sending the delivery job failed; the timer job will retry.")
        return False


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
    """Timer step: send jobs Delivery does not have yet, and cancellations it
    has not confirmed. Returns how many were completed."""
    unsent = DeliveryRequest.objects.filter(job_created_at__isnull=True, cancel_requested_at__isnull=True,
                                            order__status__in=SENDABLE).order_by("id")
    uncancelled = DeliveryRequest.objects.filter(cancel_requested_at__isnull=False,
                                                 job_cancelled_at__isnull=True).order_by("id")
    done = sum(1 for order_pk in list(unsent.values_list("order_id", flat=True)[:limit]) if send_job(order_pk))
    done += sum(1 for order_pk in list(uncancelled.values_list("order_id", flat=True)[:limit])
                if cancel_job(order_pk))
    return done
