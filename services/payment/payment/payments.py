"""LP-96: the demo payment provider's rules. No real provider, no real money.

Test cards (any future expiry, any 3-4 digit CVC):
    4242 4242 4242 4242   succeeds
    4000 0000 0000 0002   declined ("Card declined")
    4000 0000 0000 9995   fails ("Insufficient funds")
Any other number is refused with "Use a test card" and nothing is recorded.

charge() is idempotent by order_ref: the same order again answers with the
payment already made, so a retried request (a lost answer, a double click)
never charges twice. refund() is idempotent too.

Only the last 4 digits are kept. The full number and the CVC exist only in
this request's memory; they are never stored, logged or put in an error.
"""

import re
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import Payment, PaymentStatus

TEST_CARDS = {
    "4242424242424242": (PaymentStatus.SUCCEEDED, "", ""),
    "4000000000000002": (PaymentStatus.DECLINED, "card_declined", "Card declined"),
    "4000000000009995": (PaymentStatus.FAILED, "insufficient_funds", "Insufficient funds"),
}
MAX_AMOUNT = Decimal("10000")
EXPIRY = re.compile(r"^(0[1-9]|1[0-2])\s*/\s*([0-9]{2})$")


class PaymentRefused(Exception):
    """Nothing was charged or recorded. code/detail go into the answer."""

    def __init__(self, code, detail, http_status, **extra):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.http_status = http_status
        self.extra = extra

    @property
    def body(self):
        return {"code": self.code, "detail": self.detail, **self.extra}


def _digits(value):
    return re.sub(r"[\s-]", "", value) if isinstance(value, str) else ""


def _amount(value):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        amount = None
    if amount is None or not amount.is_finite() or amount <= 0 or amount > MAX_AMOUNT \
            or amount != amount.quantize(Decimal("0.01")):
        raise PaymentRefused("invalid_request", "amount must be from 0.01 to 10000.00.", 400)
    return amount.quantize(Decimal("0.01"))


def _expiry_ok(value, today):
    match = EXPIRY.match(value.strip()) if isinstance(value, str) else None
    if not match:
        return False
    month, year = int(match.group(1)), 2000 + int(match.group(2))
    return (year, month) >= (today.year, today.month)


def _cvc_ok(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9]{3,4}", value.strip()) is not None


def charge(data, now=None):
    """(payment, created). Raises PaymentRefused for a bad request or a card
    that is not a test card; a declined or failed test card is a payment
    with that status (the answer is definitive)."""
    if not isinstance(data, dict):
        raise PaymentRefused("invalid_request", "Send a JSON object.", 400)
    try:
        order_ref = uuid.UUID(str(data.get("order_ref", "")))
    except ValueError:
        raise PaymentRefused("invalid_request", "order_ref must be a UUID.", 400) from None
    customer = data.get("customer_user_id")
    if isinstance(customer, bool) or not isinstance(customer, int) or customer < 1:
        raise PaymentRefused("invalid_request", "customer_user_id must be a positive whole number.", 400)
    amount = _amount(data.get("amount"))
    if data.get("currency", "USD") != "USD":
        raise PaymentRefused("invalid_request", "Only USD is accepted.", 400)

    existing = Payment.objects.filter(order_ref=order_ref).first()
    if existing is not None:
        if existing.amount != amount or existing.customer_user_id != customer:
            raise PaymentRefused("order_ref_reused", "This order was already paid with other details.", 409)
        return existing, False

    number = _digits(data.get("card_number"))
    if number not in TEST_CARDS:
        raise PaymentRefused("use_test_card", "Use a test card", 400)
    moment = now or timezone.now()
    if not _expiry_ok(data.get("expiry"), timezone.localdate(moment) if timezone.is_aware(moment) else date.today()):
        raise PaymentRefused("invalid_expiry", "Check the expiry date (MM/YY).", 400)
    if not _cvc_ok(data.get("cvc")):
        raise PaymentRefused("invalid_cvc", "Check the CVC (3 or 4 digits).", 400)

    status, code, message = TEST_CARDS[number]
    try:
        with transaction.atomic():
            payment = Payment.objects.create(
                order_ref=order_ref, customer_user_id=customer, amount=amount, currency="USD",
                card_last4=number[-4:], status=status, failure_code=code, failure_message=message,
                created_at=moment)
    except IntegrityError:
        # The same request arrived twice at once; the other one decided.
        return Payment.objects.get(order_ref=order_ref), False
    return payment, True


def refund(ref, reason="", now=None):
    """Give a succeeded payment's money back. Repeating it answers the same."""
    reason = reason.strip()[:200] if isinstance(reason, str) else ""
    with transaction.atomic():
        payment = Payment.objects.select_for_update().filter(order_ref=ref).first()
        if payment is None:
            raise PaymentRefused("not_found", "No payment for this order.", 404)
        if payment.status == PaymentStatus.REFUNDED:
            return payment
        if payment.status != PaymentStatus.SUCCEEDED:
            raise PaymentRefused("not_refundable", "Only a successful payment can be refunded.", 409,
                                 payment=payment_data(payment))
        payment.status = PaymentStatus.REFUNDED
        payment.refunded_at = now or timezone.now()
        payment.refund_reason = reason
        payment.save(update_fields=["status", "refunded_at", "refund_reason"])
    return payment


def _iso(moment):
    return moment.isoformat() if moment else None


def payment_data(payment):
    return {
        "transaction_id": str(payment.transaction_id),
        "order_ref": str(payment.order_ref),
        "amount": str(payment.amount),
        "currency": payment.currency,
        "card_last4": payment.card_last4,
        "status": payment.status,
        "failure_code": payment.failure_code,
        "failure_message": payment.failure_message,
        "created_at": _iso(payment.created_at),
        "refunded_at": _iso(payment.refunded_at),
    }
