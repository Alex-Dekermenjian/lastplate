"""LP-17: orders, their items and their history.

Reservations owns these tables and nothing else. Customers, restaurants,
branches and listings belong to other services, so they are stored as plain
IDs, never as a ForeignKey (docs/microservices-plan.md §3).

Rules kept here, whatever code calls them:
- orders, order lines and history rows are never deleted;
- an order's status changes only through reservations.orders.change_status,
  which writes the history row in the same transaction;
- an order line is a copy of the offer when the order was placed and is never
  edited afterwards, so later edits by the restaurant do not change it.
"""

import uuid

from django.db import models
from django.db.models import Q
from django.utils import timezone

# Pickup codes: 6 characters from letters and digits, without 0/O/1/I, which
# are easy to confuse when read out at the counter.
PICKUP_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PICKUP_CODE_LENGTH = 6
PICKUP_CODE_REGEX = r"^[A-HJ-NP-Z2-9]{6}$"


class NotDeletable(Exception):
    """Raised when code tries to delete an order, an order line or history."""


class StatusChangeRefused(Exception):
    """Raised when a status change does not go through change_status."""


class Status(models.TextChoices):
    # Labels are the words customers and shops see (docs/microservices-plan.md
    # §6). PROCESSING and NOT_RESERVED are internal and never shown as orders.
    PROCESSING = "PROCESSING", "Processing"
    # LP-96: Pay online: the stock is held while the customer pays.
    PAYMENT_PENDING = "PAYMENT_PENDING", "Awaiting payment"
    CONFIRMED = "CONFIRMED", "Reserved"
    NOT_RESERVED = "NOT_RESERVED", "Not reserved"
    CANCELLED = "CANCELLED", "Cancelled"
    COLLECTED = "COLLECTED", "Paid"
    EXPIRED = "EXPIRED", "Expired"


# The four statuses customers and shops ever see, with their wording.
VISIBLE_STATUSES = {
    # LP-96: the customer sees it while paying (restaurants never do).
    Status.PAYMENT_PENDING: "Awaiting payment",
    Status.CONFIRMED: "Reserved",
    Status.COLLECTED: "Paid",
    Status.CANCELLED: "Cancelled",
    Status.EXPIRED: "Expired",
}
# Orders that still hold a pickup code at the counter.
OPEN_STATUSES = (Status.PROCESSING, Status.PAYMENT_PENDING, Status.CONFIRMED)


class SyncState(models.TextChoices):
    """Internal only: whether Marketplace agrees with status (§6)."""

    ALLOCATE_PENDING = "ALLOCATE_PENDING", "Allocation call not yet answered"
    RELEASE_PENDING = "RELEASE_PENDING", "Release not yet acknowledged"
    CONSUME_PENDING = "CONSUME_PENDING", "Consume not yet acknowledged"
    SHOP_CANCEL_PENDING = "SHOP_CANCEL_PENDING", "Shop-cancel not yet acknowledged"
    SYNCED = "SYNCED", "Synced with Marketplace"
    NEEDS_ATTENTION = "NEEDS_ATTENTION", "Needs staff attention"


class CancelledBy(models.TextChoices):
    CUSTOMER = "CUSTOMER", "Customer"
    SHOP = "SHOP", "Restaurant"
    ADMIN = "ADMIN", "Admin"


class Actor(models.TextChoices):
    CUSTOMER = "CUSTOMER", "Customer"
    SHOP = "SHOP", "Restaurant"
    ADMIN = "ADMIN", "Admin"
    SYSTEM = "SYSTEM", "System"


class Fulfilment(models.TextChoices):
    """LP-94: how the customer gets the food. Pickup is what LastPlate always did."""

    PICKUP = "PICKUP", "Pickup"
    DELIVERY = "DELIVERY", "Delivery"


class PaymentMethod(models.TextChoices):
    """LP-96: cash at pickup or on delivery (as always), or paid online."""

    CASH = "CASH", "Cash"
    ONLINE = "ONLINE", "Paid online"


class RefundState(models.TextChoices):
    """LP-96: a paid-online order that was cancelled gets its money back."""

    NONE = "", "Not refunded"
    REFUND_PENDING = "REFUND_PENDING", "Refund pending"
    REFUNDED = "REFUNDED", "Refunded"


class DeliveryStep(models.TextChoices):
    """LP-95: where a delivery order is. The Delivery service owns the job and
    its step times; this is Reservations' copy of the step, changed only by
    reservations.delivery_steps under the order's lock, together with the
    notification and the event of that step."""

    REQUESTED = "REQUESTED", "Waiting for the restaurant"
    ACCEPTED = "ACCEPTED", "Accepted"
    PREPARING = "PREPARING", "Preparing"
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY", "Out for delivery"
    DELIVERED = "DELIVERED", "Delivered"


# LP-95: the order of the steps; they only ever move forward, one at a time.
DELIVERY_STEPS = [DeliveryStep.REQUESTED, DeliveryStep.ACCEPTED, DeliveryStep.PREPARING,
                  DeliveryStep.OUT_FOR_DELIVERY, DeliveryStep.DELIVERED]


class NoDeleteQuerySet(models.QuerySet):
    def delete(self):
        raise NotDeletable(f"{self.model.__name__} rows are never deleted.")

    delete.queryset_only = True


class OrderQuerySet(NoDeleteQuerySet):
    def update(self, **kwargs):
        if "status" in kwargs:
            raise StatusChangeRefused("Change an order's status with reservations.orders.change_status.")
        return super().update(**kwargs)

    def visible_to_users(self):
        """Orders customers and shops see: never PROCESSING or NOT_RESERVED."""
        return self.filter(status__in=list(VISIBLE_STATUSES))


class Order(models.Model):
    """One checkout from one branch of one restaurant."""

    # Generated here and stored before any call to another service (§6).
    reservation_ref = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    # The customer's retry key for one checkout; retries are handled by LP-21.
    request_key = models.CharField(max_length=64)

    # Plain IDs owned by other services: Accounts user, Marketplace shop/branch.
    customer_user_id = models.PositiveBigIntegerField(db_index=True)
    customer_first_name = models.CharField(max_length=150, blank=True, default="")
    shop_id = models.PositiveBigIntegerField(db_index=True)
    branch_id = models.PositiveBigIntegerField()

    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PROCESSING)
    sync_state = models.CharField(max_length=24, choices=SyncState.choices, default=SyncState.ALLOCATE_PENDING)

    pickup_code = models.CharField(max_length=PICKUP_CODE_LENGTH)
    # Paid in cash at pickup: the sum of the lines' quantity x unit price.
    total_cash = models.DecimalField(max_digits=10, decimal_places=2)

    created_at = models.DateTimeField(default=timezone.now, editable=False)
    pick_up_by = models.DateTimeField()

    cancelled_by = models.CharField(max_length=10, choices=CancelledBy.choices, blank=True)
    cancel_reason = models.TextField(blank=True)
    collected_at = models.DateTimeField(null=True, blank=True)
    consumption_started_at = models.DateTimeField(null=True, blank=True)
    collection_version = models.PositiveIntegerField(default=0)
    customer_phone = models.CharField(max_length=32, blank=True, default="")

    # LP-78: where to collect, copied from Marketplace at checkout. The README
    # rule: the agreed address is saved with the order and never changes
    # later. Empty for orders placed before LP-78.
    shop_name = models.CharField(max_length=200, blank=True, default="")
    branch_name = models.CharField(max_length=100, blank=True, default="")
    pickup_address = models.CharField(max_length=255, blank=True, default="")
    shop_phone = models.CharField(max_length=150, blank=True, default="")

    # LP-94: pickup (as always) or delivery. For delivery, the fee agreed at
    # checkout (from Marketplace, never from the browser) is a snapshot that
    # never changes, and total_cash already includes it, once.
    fulfilment = models.CharField(max_length=10, choices=Fulfilment.choices, default=Fulfilment.PICKUP,
                                  db_default=Fulfilment.PICKUP)
    delivery_fee = models.DecimalField(max_digits=8, decimal_places=2, default=0, db_default=0)
    # LP-95: the delivery's current step (blank for pickup orders).
    delivery_step = models.CharField(max_length=20, choices=DeliveryStep.choices, blank=True, default="",
                                     db_default="")

    # LP-96: how it is paid. Cash is what LastPlate always did. For Pay online
    # the order keeps the Payment service's transaction id and the card's
    # last 4 digits only (never the full number or the CVC).
    payment_method = models.CharField(max_length=10, choices=PaymentMethod.choices, default=PaymentMethod.CASH,
                                      db_default=PaymentMethod.CASH)
    paid_online_at = models.DateTimeField(null=True, blank=True)
    payment_transaction_id = models.UUIDField(null=True, blank=True)
    card_last4 = models.CharField(max_length=4, blank=True, default="", db_default="")
    payment_failure = models.CharField(max_length=200, blank=True, default="", db_default="")
    refund_state = models.CharField(max_length=20, choices=RefundState.choices, blank=True, default="",
                                    db_default="")
    refunded_at = models.DateTimeField(null=True, blank=True)
    refund_attempts = models.PositiveIntegerField(default=0, db_default=0)

    objects = OrderQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["customer_user_id", "request_key"], name="order_unique_request_key"),
            # The code a customer shows at the counter is unique among the
            # branch's open orders and Paid orders awaiting the irreversible
            # consumption claim. Undo must never collide with a new order.
            models.UniqueConstraint(
                fields=["branch_id", "pickup_code"],
                condition=Q(status__in=["PROCESSING", "PAYMENT_PENDING", "CONFIRMED"]) | Q(
                    status="COLLECTED", sync_state="CONSUME_PENDING", consumption_started_at__isnull=True),
                name="order_unique_open_pickup_code_per_branch",
            ),
            models.CheckConstraint(condition=Q(pickup_code__regex=PICKUP_CODE_REGEX), name="order_pickup_code_format"),
            models.CheckConstraint(condition=Q(total_cash__gte=0), name="order_total_cash_not_negative"),
            # Cancelled orders always say who cancelled; others never do.
            models.CheckConstraint(
                condition=(Q(status="CANCELLED") & ~Q(cancelled_by=""))
                | (~Q(status="CANCELLED") & Q(cancelled_by="")),
                name="order_cancelled_by_matches_status",
            ),
            # Paid orders always have a collection time; others never do.
            models.CheckConstraint(
                condition=(Q(status="COLLECTED") & Q(collected_at__isnull=False))
                | (~Q(status="COLLECTED") & Q(collected_at__isnull=True)),
                name="order_collected_at_matches_status",
            ),
            # LP-94: pickup orders never carry a delivery fee.
            models.CheckConstraint(condition=Q(fulfilment__in=["PICKUP", "DELIVERY"]),
                                   name="order_valid_fulfilment"),
            models.CheckConstraint(
                condition=Q(delivery_fee__gte=0) & (Q(fulfilment="DELIVERY") | Q(delivery_fee=0)),
                name="order_delivery_fee_only_for_delivery",
            ),
        ]
        indexes = [models.Index(fields=["branch_id", "status"], name="order_branch_status")]

    def __str__(self):
        return f"Order {self.pickup_code} ({self.get_status_display()})"

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._saved_status = instance.__dict__.get("status")
        return instance

    def save(self, *args, **kwargs):
        saved_status = getattr(self, "_saved_status", None)
        if saved_status is not None and self.status != saved_status and not getattr(self, "_status_change_allowed", False):
            raise StatusChangeRefused("Change an order's status with reservations.orders.change_status.")
        super().save(*args, **kwargs)
        self._saved_status = self.status

    def delete(self, *args, **kwargs):
        raise NotDeletable("Orders are never deleted.")

    @property
    def status_label(self):
        """The wording customers and shops see, or None if never shown."""
        return VISIBLE_STATUSES.get(self.status)

    @property
    def is_delivery(self):
        return self.fulfilment == Fulfilment.DELIVERY

    @property
    def items_total(self):
        """LP-94: what the food costs, without the delivery fee."""
        return self.total_cash - self.delivery_fee


class DeliveryRequest(models.Model):
    """LP-94: where a delivery order goes, as the customer entered it, and
    whether the Delivery service has the job yet.

    Saved with the order, before any call to Delivery, so the job can be sent
    again by the timer if Delivery was down (plan section 6, the same pattern
    as Marketplace's stock). The job itself (its status, courier and times)
    belongs to the Delivery service; this row only remembers what to send and
    whether Delivery acknowledged it. Never deleted.
    """

    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name="delivery")
    address = models.CharField(max_length=255)
    area = models.CharField(max_length=100)
    phone = models.CharField(max_length=32)
    notes = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    # Set when Delivery confirmed it has the job (201 or 200).
    job_created_at = models.DateTimeField(null=True, blank=True)
    # How many times the job was sent without an answer, and the last time.
    attempts = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    # The order was cancelled: Delivery must cancel the job too. Set in the
    # same transaction as the cancellation; job_cancelled_at once Delivery agreed.
    cancel_requested_at = models.DateTimeField(null=True, blank=True)
    job_cancelled_at = models.DateTimeField(null=True, blank=True)

    objects = NoDeleteQuerySet.as_manager()

    def __str__(self):
        return f"Delivery to {self.area} for {self.order}"

    def delete(self, *args, **kwargs):
        raise NotDeletable("Delivery requests are never deleted.")


class OrderLine(models.Model):
    """One item of an order: a copy of the offer when the order was placed."""

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="lines")
    # Marketplace listing ID; a plain ID, never a ForeignKey.
    listing_id = models.PositiveBigIntegerField()
    quantity = models.PositiveIntegerField()
    title = models.CharField(max_length=200)
    unit_price = models.DecimalField(max_digits=8, decimal_places=2)
    # LP-52: the offer's original price ("worth") when ordered, so "Your
    # impact" can say how much the customer saved. Null for orders placed
    # before LP-52, which then count as saving nothing.
    original_unit_price = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    pickup_start = models.DateTimeField()
    pickup_end = models.DateTimeField()

    objects = NoDeleteQuerySet.as_manager()

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["order", "listing_id"], name="orderline_one_line_per_listing"),
            models.CheckConstraint(condition=Q(quantity__gte=1), name="orderline_quantity_positive"),
            models.CheckConstraint(condition=Q(unit_price__gte=0), name="orderline_unit_price_not_negative"),
            models.CheckConstraint(condition=Q(original_unit_price__isnull=True) | Q(original_unit_price__gte=0),
                                   name="orderline_original_price_not_negative"),
            models.CheckConstraint(condition=Q(pickup_end__gt=models.F("pickup_start")), name="orderline_window_ends_after_start"),
        ]

    def __str__(self):
        return f"{self.quantity} x {self.title}"

    @property
    def line_total(self):
        return self.quantity * self.unit_price

    def save(self, *args, **kwargs):
        if self.pk is not None and not self._state.adding:
            raise StatusChangeRefused("Order lines are a copy taken when the order was placed and are never edited.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise NotDeletable("Order lines are never deleted.")


class OrderEvent(models.Model):
    """One status change of an order: what, who, why and when."""

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="events")
    # Blank only for the first row, written when the order is created.
    from_status = models.CharField(max_length=20, choices=Status.choices, blank=True)
    to_status = models.CharField(max_length=20, choices=Status.choices)
    actor = models.CharField(max_length=10, choices=Actor.choices)
    reason = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    objects = NoDeleteQuerySet.as_manager()

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.from_status or '-'} → {self.to_status} by {self.get_actor_display()}"

    def save(self, *args, **kwargs):
        if self.pk is not None and not self._state.adding:
            raise StatusChangeRefused("Order history is never edited.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise NotDeletable("Order history is never deleted.")


class StrikeRemoval(models.Model):
    """LP-80: the admin removed one Expired order's strike, and why.

    Strikes themselves are not stored: they are the customer's Expired orders
    of the last 30 days (reservations.strikes). Only removals need a record.
    Never edited or deleted, so the reason stays on file.
    """

    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name="strike_removal")
    reason = models.TextField()
    # The Accounts admin who removed it; a plain ID, never a ForeignKey.
    removed_by_user_id = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    objects = NoDeleteQuerySet.as_manager()

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~Q(reason=""), name="strikeremoval_reason_required"),
        ]

    def __str__(self):
        return f"Strike removed from {self.order}"

    def save(self, *args, **kwargs):
        if self.pk is not None and not self._state.adding:
            raise StatusChangeRefused("A removed strike is never edited.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise NotDeletable("Removed strikes are never deleted.")


class CustomerBlock(models.Model):
    """LP-60: the admin blocked a customer from ordering until a date.

    Separate from LP-80's strikes (those block by themselves). Never deleted:
    unblocking (or a newer block) only sets lifted_at, so the history stays.
    """

    customer_user_id = models.PositiveBigIntegerField(db_index=True)
    blocked_until = models.DateTimeField()
    reason = models.TextField()
    # Accounts admins; plain IDs, never ForeignKeys.
    blocked_by_user_id = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    lifted_at = models.DateTimeField(null=True, blank=True)
    lifted_by_user_id = models.PositiveBigIntegerField(null=True, blank=True)

    objects = NoDeleteQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.CheckConstraint(condition=~Q(reason=""), name="customerblock_reason_required"),
        ]

    def __str__(self):
        return f"Customer {self.customer_user_id} blocked until {self.blocked_until:%Y-%m-%d}"

    def delete(self, *args, **kwargs):
        raise NotDeletable("Customer blocks are never deleted.")


class NotificationKind(models.TextChoices):
    TEN_MINUTES_LEFT = "TEN_MINUTES_LEFT", "10 minutes left"
    SHOP_CANCELLED = "SHOP_CANCELLED", "Cancelled by the restaurant"
    EXPIRED = "EXPIRED", "Expired"
    # LP-95: one per delivery step.
    DELIVERY_ACCEPTED = "DELIVERY_ACCEPTED", "Delivery accepted"
    DELIVERY_PREPARING = "DELIVERY_PREPARING", "Delivery being prepared"
    DELIVERY_ON_THE_WAY = "DELIVERY_ON_THE_WAY", "Delivery on the way"
    DELIVERY_DELIVERED = "DELIVERY_DELIVERED", "Delivered"
    # LP-98: "Order placed! We sent it to <restaurant>."
    ORDER_PLACED = "ORDER_PLACED", "Order placed"
    # LP-96: one each.
    PAYMENT_SUCCEEDED = "PAYMENT_SUCCEEDED", "Payment succeeded"
    PAYMENT_FAILED = "PAYMENT_FAILED", "Payment failed"
    PAYMENT_REFUNDED = "PAYMENT_REFUNDED", "Payment refunded"


class Notification(models.Model):
    """LP-41: something the customer should know about one of their orders.

    In-app only (no email, no push). Written in the same transaction as the
    OrderEvent for a status change, or by the timer for the "10 minutes left"
    reminder. One row per order and kind, so the same notification is never
    created twice, whatever runs twice.
    """

    # Public reference used by the API, so the row id is never exposed.
    ref = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="notifications")
    # The order's customer, copied here so "mine" is one indexed filter.
    customer_user_id = models.PositiveBigIntegerField(db_index=True)
    kind = models.CharField(max_length=20, choices=NotificationKind.choices)
    # The wording the customer sees, fixed when the event happens.
    message = models.TextField()
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["order", "kind"], name="notification_one_per_order_and_kind"),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} for order {self.order_id}"


class Rating(models.Model):
    """LP-81: what a customer thought of a Paid order, 1 to 5 stars and an
    optional short comment.

    One per order (a database rule, not only a check in code), and only for
    the order's own customer within 7 days of paying (reservations.ratings).
    The restaurant is copied from the order so a shop's average is one
    indexed filter. The admin can hide the comment; the stars still count.
    """

    ref = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name="rating")
    customer_user_id = models.PositiveBigIntegerField(db_index=True)
    shop_id = models.PositiveBigIntegerField(db_index=True)
    stars = models.PositiveSmallIntegerField()
    comment = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    # Set by the admin (an Accounts user ID, never a ForeignKey) to hide an abusive comment.
    comment_hidden_at = models.DateTimeField(null=True, blank=True)
    comment_hidden_by_user_id = models.PositiveBigIntegerField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.CheckConstraint(condition=Q(stars__gte=1) & Q(stars__lte=5), name="rating_stars_one_to_five"),
            models.CheckConstraint(
                condition=(Q(comment_hidden_at__isnull=True) & Q(comment_hidden_by_user_id__isnull=True))
                | (Q(comment_hidden_at__isnull=False) & Q(comment_hidden_by_user_id__isnull=False)),
                name="rating_hidden_by_matches_hidden_at",
            ),
        ]

    def __str__(self):
        return f"{self.stars} stars for order {self.order_id}"


class OutboxEvent(models.Model):
    """LP-90: an order event waiting to be sent (or already sent) to the
    Redis Stream. Written in the same transaction as the status change, so
    it exists exactly when the change was committed (reservations.events)."""

    event_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    event_type = models.CharField(max_length=32)
    reservation_ref = models.UUIDField(db_index=True)
    payload = models.JSONField()
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    # Null until the stream accepted it; the timer job retries those.
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["id"]
        indexes = [models.Index(fields=["published_at", "id"], name="outbox_unpublished")]

    def __str__(self):
        return f"{self.event_type} {self.event_id}"


class ProcessedEvent(models.Model):
    """LP-90: an event the consumer already applied. Delivery is at least
    once; a second delivery of the same event_id is skipped."""

    event_id = models.UUIDField(unique=True)
    event_type = models.CharField(max_length=32)
    processed_at = models.DateTimeField(default=timezone.now, editable=False)

    def __str__(self):
        return f"{self.event_type} {self.event_id}"
