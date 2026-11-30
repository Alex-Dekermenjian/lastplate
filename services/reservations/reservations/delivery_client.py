"""LP-94: Reservations' calls to the Delivery service.

Internal job API, with this service's name and key in X-Service-Name /
X-Service-Key (the key is never logged). Answers are sorted like the stock
calls (marketplace_client):
- DONE: Delivery confirmed (a repeat answers the same: create and cancel are
  idempotent by order_ref);
- UNKNOWN: timeout, connection error or 5xx; the outcome is not known, so
  the timer tries again;
- FAULT: an answer that must not happen (400, 401, 403, a conflict): logged
  for staff, never retried blindly.

LP-89: every call goes through Delivery's own circuit breaker, and only
these idempotent calls are retried.
"""

import json
import logging
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings

from config import request_log

from . import resilience

logger = logging.getLogger("reservations.delivery")

SERVICE_NAME = "reservations"
DONE, UNKNOWN, FAULT = "DONE", "UNKNOWN", "FAULT"


class DeliveryUnavailable(Exception):
    """No usable answer from Delivery; the outcome is unknown."""


def _json(raw):
    try:
        return json.loads(raw or b"null")
    except ValueError:
        return None


def _request(method, path, payload=None):
    if not settings.DELIVERY_SERVICE_KEY:
        logger.error("DELIVERY_SERVICE_KEY is not set; Delivery will refuse every job call.")
        raise DeliveryUnavailable("Delivery service key is not configured")
    headers = {"Accept": "application/json", "X-Service-Name": SERVICE_NAME,
               "X-Service-Key": settings.DELIVERY_SERVICE_KEY}
    if request_log.current_request_id():
        headers[request_log.HEADER] = request_log.current_request_id()
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(settings.DELIVERY_SERVICE_URL + path, data=data, method=method, headers=headers)

    def attempt():
        try:
            with urlopen(request, timeout=settings.DELIVERY_TIMEOUT_SECONDS) as response:
                return response.status, _json(response.read())
        except HTTPError as error:
            if error.code in (502, 503, 504):
                raise resilience.TemporaryError("delivery") from None
            if error.code >= 500:
                raise DeliveryUnavailable(f"Delivery answered {error.code}") from None
            return error.code, _json(error.read())
        except (URLError, TimeoutError, OSError) as error:
            if isinstance(getattr(error, "reason", error), (ConnectionRefusedError, ConnectionResetError)):
                raise resilience.TemporaryError("delivery") from None
            raise DeliveryUnavailable("Delivery could not be reached") from None

    # Creating and cancelling a job are idempotent by order_ref: safe to repeat.
    return resilience.call("delivery", attempt, safe_to_retry=True, unavailable=DeliveryUnavailable)


def _is_job(body, ref):
    return isinstance(body, dict) and body.get("order_ref") == str(ref)


def create_job(payload):
    """Ask Delivery to create the job. DONE, UNKNOWN or FAULT."""
    try:
        status, body = _request("POST", "/internal/jobs", payload)
    except DeliveryUnavailable:
        return UNKNOWN
    if status in (200, 201) and _is_job(body, payload["order_ref"]):
        return DONE
    logger.error("Unexpected create-job answer %s (%s) for %s", status,
                 body.get("code", "?") if isinstance(body, dict) else "?", payload["order_ref"])
    return FAULT


def cancel_job(ref, reason):
    """Ask Delivery to cancel the job. DONE (also when Delivery never had
    it: there is nothing to cancel), UNKNOWN or FAULT."""
    try:
        status, body = _request("POST", f"/internal/jobs/{ref}/cancel", {"reason": str(reason)[:200]})
    except DeliveryUnavailable:
        return UNKNOWN
    if status == 200 and _is_job(body, ref) and body.get("status") == "CANCELLED":
        return DONE
    if status == 404:
        return DONE
    logger.error("Unexpected cancel-job answer %s (%s) for %s", status,
                 body.get("code", "?") if isinstance(body, dict) else "?", ref)
    return FAULT


REFUSED = "REFUSED"


def advance_job(ref, step, courier_name="", courier_phone=""):
    """LP-95: move the job one step forward. Returns (result, body):
    DONE (Delivery is at that step now, also on a repeat), REFUSED (Delivery
    said no: the body has its code and detail), UNKNOWN or FAULT."""
    try:
        status, body = _request("POST", f"/internal/jobs/{ref}/advance",
                                {"step": step, "courier_name": courier_name, "courier_phone": courier_phone})
    except DeliveryUnavailable:
        return UNKNOWN, None
    if status == 200 and _is_job(body, ref) and body.get("status") == step:
        return DONE, body
    if status in (400, 409) and isinstance(body, dict) and body.get("code") in (
            "steps_only_forward", "cancelled", "courier_required"):
        return REFUSED, body
    logger.error("Unexpected advance-job answer %s (%s) for %s", status,
                 body.get("code", "?") if isinstance(body, dict) else "?", ref)
    return FAULT, body if isinstance(body, dict) else None
