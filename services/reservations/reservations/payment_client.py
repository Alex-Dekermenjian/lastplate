"""LP-96: Reservations' calls to the (demo) Payment service.

Synchronous: when the customer presses Pay, Reservations calls Payment and
waits for its answer before showing the result. Every call goes through
Payment's own LP-89 circuit breaker with a short timeout. Charging and
refunding are idempotent by order_ref, so a retried call never charges or
refunds twice.

Answers:
- SUCCEEDED / DECLINED / FAILED: Payment decided (definitive);
- INVALID: Payment refused the card details (not a test card, a bad expiry
  or CVC): nothing was charged and the customer can correct them;
- UNAVAILABLE: timeout, connection error, 5xx or an open circuit; the
  outcome is unknown, so the order is never confirmed on it;
- FAULT: an answer that must not happen (a bad key, a broken body).

The card number and CVC go only in the request body; they are never logged
or put in an error message.
"""

import json
import logging
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings
from django.views.decorators.debug import sensitive_variables

from config import request_log

from . import resilience

logger = logging.getLogger("reservations.payment")

SERVICE_NAME = "reservations"
SUCCEEDED, DECLINED, FAILED = "SUCCEEDED", "DECLINED", "FAILED"
INVALID, UNAVAILABLE, FAULT, DONE = "INVALID", "UNAVAILABLE", "FAULT", "DONE"


class PaymentUnavailable(Exception):
    """No usable answer from Payment; the outcome is unknown."""


def _json(raw):
    try:
        return json.loads(raw or b"null")
    except ValueError:
        return None


@sensitive_variables("payload", "data")
def _request(method, path, payload=None, safe_to_retry=True):
    if not settings.PAYMENT_SERVICE_KEY:
        logger.error("PAYMENT_SERVICE_KEY is not set; Payment will refuse every call.")
        raise PaymentUnavailable("Payment service key is not configured")
    headers = {"Accept": "application/json", "X-Service-Name": SERVICE_NAME,
               "X-Service-Key": settings.PAYMENT_SERVICE_KEY}
    if request_log.current_request_id():
        headers[request_log.HEADER] = request_log.current_request_id()
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(settings.PAYMENT_SERVICE_URL + path, data=data, method=method, headers=headers)

    def attempt():
        try:
            with urlopen(request, timeout=settings.PAYMENT_TIMEOUT_SECONDS) as response:
                return response.status, _json(response.read())
        except HTTPError as error:
            if error.code in (502, 503, 504):
                raise resilience.TemporaryError("payment") from None
            if error.code >= 500:
                raise PaymentUnavailable(f"Payment answered {error.code}") from None
            return error.code, _json(error.read())
        except (URLError, TimeoutError, OSError) as error:
            if isinstance(getattr(error, "reason", error), (ConnectionRefusedError, ConnectionResetError)):
                raise resilience.TemporaryError("payment") from None
            raise PaymentUnavailable("Payment could not be reached") from None

    return resilience.call("payment", attempt, safe_to_retry=safe_to_retry, unavailable=PaymentUnavailable)


@sensitive_variables("card", "payload")
def charge(order, card):
    """Charge the order's total. Returns (result, body)."""
    payload = {"order_ref": str(order.reservation_ref), "customer_user_id": order.customer_user_id,
               "amount": str(order.total_cash), "currency": "USD",
               "card_number": card.get("number", ""), "expiry": card.get("expiry", ""), "cvc": card.get("cvc", "")}
    try:
        # Idempotent by order_ref at Payment, so a fast retry never charges twice.
        status, body = _request("POST", "/internal/payments", payload)
    except PaymentUnavailable:
        return UNAVAILABLE, None
    if status in (200, 201) and isinstance(body, dict) and body.get("order_ref") == str(order.reservation_ref) \
            and body.get("status") in (SUCCEEDED, DECLINED, FAILED):
        return body["status"], body
    if status == 400 and isinstance(body, dict) and body.get("code") in (
            "use_test_card", "invalid_expiry", "invalid_cvc"):
        return INVALID, body
    logger.error("Unexpected charge answer %s (%s) for %s", status,
                 body.get("code", "?") if isinstance(body, dict) else "?", order.reservation_ref)
    return FAULT, body if isinstance(body, dict) else None


def refund(ref, reason):
    """Refund the order's payment. DONE (also when there never was a
    successful payment to refund: nothing to give back), UNAVAILABLE or FAULT."""
    try:
        status, body = _request("POST", f"/internal/payments/{ref}/refund", {"reason": str(reason)[:200]})
    except PaymentUnavailable:
        return UNAVAILABLE, None
    if status == 200 and isinstance(body, dict) and body.get("status") == "REFUNDED":
        return DONE, body
    if status == 404 or (status == 409 and isinstance(body, dict) and body.get("code") == "not_refundable"):
        return DONE, None
    logger.error("Unexpected refund answer %s for %s", status, ref)
    return FAULT, body if isinstance(body, dict) else None
