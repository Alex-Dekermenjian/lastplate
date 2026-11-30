"""LP-94: delivery jobs, owned only by the Delivery service.

One job per order that the customer asked to have delivered. Orders,
restaurants, branches and customers belong to other services, so they are
plain IDs here (docs/microservices-plan.md section 3): order_ref is the
order's reservation_ref in Reservations.

Only Reservations creates, moves and cancels a job (internal API with its
service key). A job only ever moves forward:
    REQUESTED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED
and can be CANCELLED before it is out for delivery. Each step keeps the
time it happened, so the customer's tracking can show them.
"""

from django.db import models
from django.db.models import Q
from django.utils import timezone


class JobStatus(models.TextChoices):
    REQUESTED = "REQUESTED", "Waiting for the restaurant"
    ACCEPTED = "ACCEPTED", "Accepted"
    PREPARING = "PREPARING", "Preparing"
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY", "Out for delivery"
    DELIVERED = "DELIVERED", "Delivered"
    CANCELLED = "CANCELLED", "Cancelled"


# The forward path, in order. CANCELLED is not on it.
STEPS = [JobStatus.REQUESTED, JobStatus.ACCEPTED, JobStatus.PREPARING,
         JobStatus.OUT_FOR_DELIVERY, JobStatus.DELIVERED]
# The time field each step stamps when the job reaches it.
STEP_TIME_FIELDS = {
    JobStatus.REQUESTED: "created_at",
    JobStatus.ACCEPTED: "accepted_at",
    JobStatus.PREPARING: "preparing_at",
    JobStatus.OUT_FOR_DELIVERY: "out_for_delivery_at",
    JobStatus.DELIVERED: "delivered_at",
}


class DeliveryJob(models.Model):
    # The order in Reservations (its reservation_ref); one job per order.
    order_ref = models.UUIDField(unique=True)
    # Plain IDs owned by other services: Marketplace shop/branch, Accounts customer.
    shop_id = models.PositiveBigIntegerField(db_index=True)
    branch_id = models.PositiveBigIntegerField()
    customer_user_id = models.PositiveBigIntegerField(db_index=True)

    # Where to and how to reach the customer, as they entered it at checkout.
    address = models.CharField(max_length=255)
    area = models.CharField(max_length=100)
    phone = models.CharField(max_length=32)
    notes = models.CharField(max_length=500, blank=True, default="")
    # The fee agreed at checkout, paid in cash on delivery with the food.
    fee = models.DecimalField(max_digits=8, decimal_places=2)

    status = models.CharField(max_length=20, choices=JobStatus.choices, default=JobStatus.REQUESTED)
    courier_name = models.CharField(max_length=100, blank=True, default="")
    courier_phone = models.CharField(max_length=32, blank=True, default="")

    # When the customer placed the order (from Reservations), and each step.
    placed_at = models.DateTimeField()
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    accepted_at = models.DateTimeField(null=True, blank=True)
    preparing_at = models.DateTimeField(null=True, blank=True)
    out_for_delivery_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=200, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.CheckConstraint(condition=Q(fee__gte=0), name="deliveryjob_fee_not_negative"),
            models.CheckConstraint(condition=Q(status__in=[choice.value for choice in JobStatus]),
                                   name="deliveryjob_valid_status"),
            # Once out for delivery the courier is always known.
            models.CheckConstraint(
                condition=~Q(status__in=["OUT_FOR_DELIVERY", "DELIVERED"])
                | (~Q(courier_name="") & ~Q(courier_phone="")),
                name="deliveryjob_courier_when_out",
            ),
            models.CheckConstraint(
                condition=(Q(status="CANCELLED") & Q(cancelled_at__isnull=False))
                | (~Q(status="CANCELLED") & Q(cancelled_at__isnull=True)),
                name="deliveryjob_cancelled_at_matches_status",
            ),
        ]

    def __str__(self):
        return f"Delivery for order {self.order_ref} ({self.get_status_display()})"
