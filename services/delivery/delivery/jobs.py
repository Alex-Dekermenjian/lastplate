"""LP-94: creating and cancelling delivery jobs.

Every function here is idempotent, because Reservations repeats a call whose
answer it did not get (its timer retries until Delivery answers):
- create_job: the same order_ref with the same details returns the job that
  already exists; the same order_ref with different details is refused, so a
  job is never silently rewritten.
- cancel_job: cancelling a cancelled job answers the same again.

Delivery never reads another service's database. Everything it knows about
the order arrives in the request from Reservations.
"""

import re
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import STEP_TIME_FIELDS, STEPS, DeliveryJob, JobStatus

PHONE = re.compile(r"^[+0-9 ()-]{6,32}$")
MAX_FEE = Decimal("1000")
# Cancelling is no longer possible once the food has left the restaurant.
CANCELLABLE = (JobStatus.REQUESTED, JobStatus.ACCEPTED, JobStatus.PREPARING)


class JobRefused(Exception):
    """Nothing changed. code/detail go into the API answer."""

    def __init__(self, code, detail, http_status, **extra):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.http_status = http_status
        self.extra = extra

    @property
    def body(self):
        return {"code": self.code, "detail": self.detail, **self.extra}


def _positive_int(data, name):
    value = data.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise JobRefused("invalid_request", f"{name} must be a positive whole number.", 400)
    return value


def _text(data, name, minimum, maximum, required=True):
    value = data.get(name, "")
    if not isinstance(value, str):
        raise JobRefused("invalid_request", f"{name} must be text.", 400)
    value = value.strip()
    if (required or value) and not minimum <= len(value) <= maximum:
        raise JobRefused("invalid_request", f"{name} must be {minimum} to {maximum} characters.", 400)
    return value


def _fee(value):
    try:
        fee = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        fee = None
    if fee is None or not fee.is_finite() or fee < 0 or fee > MAX_FEE or fee != fee.quantize(Decimal("0.01")):
        raise JobRefused("invalid_request", "fee must be an amount from 0.00 to 1000.00.", 400)
    return fee.quantize(Decimal("0.01"))


def parse_job_request(data):
    """The job details Reservations sent, checked. Raises JobRefused (400)."""
    if not isinstance(data, dict):
        raise JobRefused("invalid_request", "Send a JSON object.", 400)
    try:
        order_ref = uuid.UUID(str(data.get("order_ref", "")))
    except ValueError:
        raise JobRefused("invalid_request", "order_ref must be a UUID.", 400) from None
    phone = _text(data, "phone", 6, 32)
    if not PHONE.match(phone):
        raise JobRefused("invalid_request", "phone must be a phone number.", 400)
    placed_at = parse_datetime(data.get("placed_at") or "") if isinstance(data.get("placed_at"), str) else None
    if placed_at is None or placed_at.tzinfo is None:
        raise JobRefused("invalid_request", "placed_at must be a date and time with its offset.", 400)
    return {
        "order_ref": order_ref,
        "shop_id": _positive_int(data, "shop_id"),
        "branch_id": _positive_int(data, "branch_id"),
        "customer_user_id": _positive_int(data, "customer_user_id"),
        "address": _text(data, "address", 5, 255),
        "area": _text(data, "area", 2, 100),
        "phone": phone,
        "notes": _text(data, "notes", 0, 500, required=False),
        "fee": _fee(data.get("fee")),
        "placed_at": placed_at,
    }


def _same_details(job, details):
    return all(getattr(job, name) == value for name, value in details.items())


def create_job(data, now=None):
    """(job, created). The same order_ref again returns the existing job."""
    details = parse_job_request(data)
    existing = DeliveryJob.objects.filter(order_ref=details["order_ref"]).first()
    if existing is None:
        try:
            with transaction.atomic():
                return DeliveryJob.objects.create(created_at=now or timezone.now(), **details), True
        except IntegrityError:
            # The same request arrived twice at once; the other one won.
            existing = DeliveryJob.objects.filter(order_ref=details["order_ref"]).first()
            if existing is None:
                raise
    if not _same_details(existing, details):
        raise JobRefused("order_ref_reused", "A delivery for this order already exists with other details.", 409,
                         job=job_data(existing))
    return existing, False


def cancel_job(ref, reason="", now=None):
    """Cancel the job of one order. Repeating it answers the same. Raises
    JobRefused when there is no such job or it already left the restaurant."""
    reason = (reason or "").strip()[:200] if isinstance(reason, str) else ""
    with transaction.atomic():
        job = DeliveryJob.objects.select_for_update().filter(order_ref=ref).first()
        if job is None:
            raise JobRefused("not_found", "No delivery for this order.", 404)
        if job.status == JobStatus.CANCELLED:
            return job
        if job.status not in CANCELLABLE:
            raise JobRefused("too_late", f"This delivery is already {job.get_status_display().lower()}.", 409,
                             job=job_data(job))
        job.status = JobStatus.CANCELLED
        job.cancelled_at = now or timezone.now()
        job.cancel_reason = reason
        job.save(update_fields=["status", "cancelled_at", "cancel_reason", "updated_at"])
    return job


# LP-95: the steps the restaurant moves a job through, in order.
ADVANCE_STEPS = (JobStatus.ACCEPTED, JobStatus.PREPARING, JobStatus.OUT_FOR_DELIVERY, JobStatus.DELIVERED)
NAME_MAX = 100


def advance_job(ref, to_step, courier_name="", courier_phone="", now=None):
    """LP-95: move a job one step forward. Steps only move forward and only
    one at a time; asking for the step the job is already at answers the
    same again (Reservations may repeat a call it got no answer to).
    Out for delivery needs the courier's name and phone. Raises JobRefused."""
    if to_step not in [step.value for step in ADVANCE_STEPS]:
        raise JobRefused("invalid_request", "step must be ACCEPTED, PREPARING, OUT_FOR_DELIVERY or DELIVERED.", 400)
    to_step = JobStatus(to_step)
    with transaction.atomic():
        job = DeliveryJob.objects.select_for_update().filter(order_ref=ref).first()
        if job is None:
            raise JobRefused("not_found", "No delivery for this order.", 404)
        if job.status == to_step:
            return job
        if job.status == JobStatus.CANCELLED:
            raise JobRefused("cancelled", "This delivery was cancelled.", 409, job=job_data(job))
        current = STEPS.index(JobStatus(job.status))
        if STEPS.index(to_step) != current + 1:
            following = STEPS[current + 1].label.lower() if current + 1 < len(STEPS) else "none"
            raise JobRefused("steps_only_forward",
                             f"This delivery is {job.get_status_display().lower()}; the next step is {following}.",
                             409, job=job_data(job))
        if to_step == JobStatus.OUT_FOR_DELIVERY:
            name = courier_name.strip() if isinstance(courier_name, str) else ""
            phone = courier_phone.strip() if isinstance(courier_phone, str) else ""
            if not 2 <= len(name) <= NAME_MAX or not PHONE.match(phone):
                raise JobRefused("courier_required", "Enter the courier's name and phone number.", 400)
            job.courier_name, job.courier_phone = name, phone
        job.status = to_step
        setattr(job, STEP_TIME_FIELDS[to_step], now or timezone.now())
        job.save()
    return job


# LP-95: a simple estimate of when the food arrives, from the latest step.
ETA_MINUTES = {
    JobStatus.REQUESTED: ("placed_at", 45),
    JobStatus.ACCEPTED: ("accepted_at", 40),
    JobStatus.PREPARING: ("preparing_at", 30),
    JobStatus.OUT_FOR_DELIVERY: ("out_for_delivery_at", 20),
}


def estimated_arrival(job):
    """When the food should arrive, or None once delivered or cancelled."""
    rule = ETA_MINUTES.get(JobStatus(job.status))
    if rule is None:
        return None
    start = getattr(job, rule[0]) or job.placed_at
    return start + timedelta(minutes=rule[1])


def tracking_data(job):
    """LP-95: what the customer's tracking shows. The courier only once the
    food is on its way."""
    out = job.status in (JobStatus.OUT_FOR_DELIVERY, JobStatus.DELIVERED)
    current = STEPS.index(JobStatus(job.status)) if job.status != JobStatus.CANCELLED else -1
    return {
        "order_ref": str(job.order_ref),
        "status": job.status,
        "status_label": job.get_status_display(),
        "steps": [{"step": step.value, "label": step.label, "at": _iso(getattr(job, STEP_TIME_FIELDS[step])),
                   "done": index <= current, "current": index == current}
                  for index, step in enumerate(STEPS)],
        "courier_name": job.courier_name if out else "",
        "courier_phone": job.courier_phone if out else "",
        "estimated_arrival": _iso(estimated_arrival(job)),
        "cancelled_at": _iso(job.cancelled_at),
    }


def _iso(moment):
    return moment.isoformat() if moment else None


def job_data(job):
    """What the internal API answers about a job."""
    return {
        "order_ref": str(job.order_ref),
        "shop_id": job.shop_id,
        "branch_id": job.branch_id,
        "customer_user_id": job.customer_user_id,
        "status": job.status,
        "status_label": job.get_status_display(),
        "address": job.address,
        "area": job.area,
        "phone": job.phone,
        "notes": job.notes,
        "fee": str(job.fee),
        "courier_name": job.courier_name,
        "courier_phone": job.courier_phone,
        "placed_at": _iso(job.placed_at),
        "steps": [{"step": step.value, "label": step.label, "at": _iso(getattr(job, STEP_TIME_FIELDS[step]))}
                  for step in STEPS],
        "cancelled_at": _iso(job.cancelled_at),
        "cancel_reason": job.cancel_reason,
    }
