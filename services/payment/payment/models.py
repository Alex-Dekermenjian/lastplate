"""LP-96: payments, owned only by the Payment service (a demo provider).

One payment per order (the order's reservation_ref in Reservations): the
amount, the currency, the card's last 4 digits, the status, a transaction id
and the times. The full card number and the CVC are never stored: they are
used once, in memory, to decide the answer, and then forgotten.
"""

import uuid

from django.db import models
from django.db.models import Q
from django.utils import timezone


class PaymentStatus(models.TextChoices):
    SUCCEEDED = "SUCCEEDED", "Paid"
    DECLINED = "DECLINED", "Card declined"
    FAILED = "FAILED", "Failed"
    REFUNDED = "REFUNDED", "Refunded"


class Payment(models.Model):
    # The id the customer and staff can quote; never the database row id.
    transaction_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    # The order in Reservations; one payment per order, so a repeated charge
    # request can never charge twice.
    order_ref = models.UUIDField(unique=True)
    customer_user_id = models.PositiveBigIntegerField(db_index=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default="USD")
    card_last4 = models.CharField(max_length=4)
    status = models.CharField(max_length=10, choices=PaymentStatus.choices)
    failure_code = models.CharField(max_length=32, blank=True, default="")
    failure_message = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    refunded_at = models.DateTimeField(null=True, blank=True)
    refund_reason = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.CheckConstraint(condition=Q(card_last4__regex=r"^[0-9]{4}$"), name="payment_last4_only"),
            models.CheckConstraint(condition=Q(amount__gt=0), name="payment_amount_positive"),
            models.CheckConstraint(condition=Q(status__in=["SUCCEEDED", "DECLINED", "FAILED", "REFUNDED"]),
                                   name="payment_valid_status"),
            models.CheckConstraint(
                condition=(Q(status="REFUNDED") & Q(refunded_at__isnull=False))
                | (~Q(status="REFUNDED") & Q(refunded_at__isnull=True)),
                name="payment_refunded_at_matches_status",
            ),
        ]

    def __str__(self):
        return f"{self.get_status_display()} {self.amount} {self.currency} card ending {self.card_last4}"
