"""LP-90: order events on a Redis Stream, published after the order commits.

Four events, one per status change (orders.change_status):
- OrderPlaced:    Processing -> Reserved (the checkout succeeded);
- OrderCancelled: -> Cancelled (by the customer, the restaurant or an admin);
- OrderPaid:      -> Paid;
- OrderExpired:   -> Expired.
Other changes (Not reserved, an undone payment) publish nothing.

Transactional outbox: change_status writes an OutboxEvent row in the same
transaction as the status change, so an event exists exactly when the change
was committed. After the commit it is sent to the stream (XADD). If Redis is
down or slow, the row simply stays unpublished: the order itself is already
saved and nothing waits for Redis. The timer job (run_timers, once a minute)
sends every unpublished row again, oldest first.

Consumer (manage.py consume_events, the "events" container): reads the stream
in a consumer group, and for each event, in one database transaction,
records its event_id in ProcessedEvent (unique) and does its work; a
duplicate event_id (delivery is at least once) is skipped. Its work today:
make sure the customer has the in-app notification for an expired or
restaurant-cancelled order. It calls the same idempotent function
change_status already called, so the notification is created exactly as
before LP-90, never waits for the broker, and is never created twice.

Payloads carry IDs, statuses and the reason only: no pickup code, no phone
number, no name.
"""

import json
import logging
import socket
import time
import uuid

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

logger = logging.getLogger("reservations.events")

ORDER_PLACED, ORDER_CANCELLED, ORDER_PAID, ORDER_EXPIRED = "OrderPlaced", "OrderCancelled", "OrderPaid", "OrderExpired"
# LP-95: one event per delivery step (reservations.delivery_steps), sent the
# same way. The payload has IDs and the step only: no address, phone or courier.
DELIVERY_EVENTS = {"ACCEPTED": "DeliveryAccepted", "PREPARING": "DeliveryPreparing",
                   "OUT_FOR_DELIVERY": "DeliveryOutForDelivery", "DELIVERED": "DeliveryDelivered"}
DELIVERY_EVENT_STEPS = {kind: step for step, kind in DELIVERY_EVENTS.items()}
# LP-96: after the Payment service decided (never deciding anything themselves).
PAYMENT_SUCCEEDED, PAYMENT_FAILED, PAYMENT_REFUNDED = "PaymentSucceeded", "PaymentFailed", "PaymentRefunded"
PAYMENT_OUTCOMES = {PAYMENT_SUCCEEDED: "SUCCEEDED", PAYMENT_FAILED: "FAILED", PAYMENT_REFUNDED: "REFUNDED"}

_shared = {"client": None, "url": None, "down_until": 0.0}


def event_type(from_status, to_status):
    from .models import Status

    if to_status == Status.CONFIRMED and from_status in (Status.PROCESSING, Status.PAYMENT_PENDING):
        return ORDER_PLACED
    return {Status.CANCELLED: ORDER_CANCELLED, Status.COLLECTED: ORDER_PAID,
            Status.EXPIRED: ORDER_EXPIRED}.get(to_status)


def record(order, from_status, to_status, actor, reason, moment):
    """Called by change_status inside its transaction. Writes the outbox row
    and asks for it to be published once the transaction commits."""
    from .models import OutboxEvent

    kind = event_type(from_status, to_status)
    if kind is None:
        return None
    event = OutboxEvent.objects.create(
        event_type=kind, reservation_ref=order.reservation_ref, created_at=moment,
        payload={"reservation_ref": str(order.reservation_ref), "customer_user_id": order.customer_user_id,
                 "shop_id": order.shop_id, "branch_id": order.branch_id, "from_status": str(from_status),
                 "to_status": str(to_status), "actor": str(actor), "reason": reason,
                 "total_cash": str(order.total_cash), "occurred_at": moment.isoformat()})
    transaction.on_commit(publish_pending_quietly)
    return event


def record_delivery_step(order, step, moment):
    """LP-95: called by delivery_steps.advance inside its transaction, like
    record() for status changes."""
    from .models import OutboxEvent

    event = OutboxEvent.objects.create(
        event_type=DELIVERY_EVENTS[str(step)], reservation_ref=order.reservation_ref, created_at=moment,
        payload={"reservation_ref": str(order.reservation_ref), "customer_user_id": order.customer_user_id,
                 "shop_id": order.shop_id, "branch_id": order.branch_id, "step": str(step),
                 "occurred_at": moment.isoformat()})
    transaction.on_commit(publish_pending_quietly)
    return event


def record_payment(order, kind, moment):
    """LP-96: called inside the transaction that recorded the payment's
    outcome. IDs, the amount and the outcome only: never card details."""
    from .models import OutboxEvent

    event = OutboxEvent.objects.create(
        event_type=kind, reservation_ref=order.reservation_ref, created_at=moment,
        payload={"reservation_ref": str(order.reservation_ref), "customer_user_id": order.customer_user_id,
                 "shop_id": order.shop_id, "amount": str(order.total_cash), "currency": "USD",
                 "outcome": PAYMENT_OUTCOMES[kind], "occurred_at": moment.isoformat()})
    transaction.on_commit(publish_pending_quietly)
    return event


# --- Redis --------------------------------------------------------------------

def _client():
    url = getattr(settings, "REDIS_URL", "")
    if not url or time.monotonic() < _shared["down_until"]:
        return None
    if _shared["client"] is None or _shared["url"] != url:
        factory = getattr(settings, "REDIS_CLIENT_FACTORY", None)
        if factory is not None:
            _shared["client"] = factory()
        else:
            import redis

            timeout = settings.REDIS_TIMEOUT_SECONDS
            _shared["client"] = redis.Redis.from_url(url, socket_timeout=timeout, socket_connect_timeout=timeout)
        _shared["url"] = url
    return _shared["client"]


def _failed(action):
    _shared["down_until"] = time.monotonic() + settings.REDIS_RETRY_SECONDS
    logger.warning("Redis %s failed; events stay in the outbox and are sent later.", action)


def reset():
    _shared.update(client=None, url=None, down_until=0.0)


# --- Publishing ---------------------------------------------------------------

def publish_pending(limit=200):
    """Send unpublished outbox rows to the stream, oldest first. Returns how
    many were sent. Stops at the first Redis failure; the rest wait."""
    from .models import OutboxEvent

    client = _client()
    if client is None:
        return 0
    sent = 0
    with transaction.atomic():
        rows = list(OutboxEvent.objects.select_for_update(skip_locked=True)
                    .filter(published_at__isnull=True).order_by("id")[:limit])
        for row in rows:
            try:
                client.xadd(settings.EVENTS_STREAM, {"event_id": str(row.event_id), "type": row.event_type,
                                                     "payload": json.dumps(row.payload)},
                            maxlen=settings.EVENTS_STREAM_MAXLEN, approximate=True)
            except Exception:  # noqa: BLE001 - any Redis problem: retry later
                _failed("publish")
                break
            row.published_at = timezone.now()
            row.save(update_fields=["published_at"])
            sent += 1
    return sent


def publish_pending_quietly():
    """After a commit: never raises, so placing or changing an order never
    fails because of the broker."""
    try:
        publish_pending()
    except Exception:  # noqa: BLE001
        logger.exception("Publishing events failed; the timer job retries.")


# --- Consuming ----------------------------------------------------------------

def handle(event_id, kind, payload):
    """Apply one event once. Returns False for a duplicate (already done)."""
    from . import notifications
    from .models import Actor, Order, ProcessedEvent, Status

    with transaction.atomic():
        try:
            with transaction.atomic():
                ProcessedEvent.objects.create(event_id=event_id, event_type=kind)
        except IntegrityError:
            return False
        if kind in (ORDER_CANCELLED, ORDER_EXPIRED):
            order = Order.objects.filter(reservation_ref=payload.get("reservation_ref")).first()
            if order is not None:
                notifications.on_status_change(
                    order, Status(payload["from_status"]), Status(payload["to_status"]),
                    Actor(payload["actor"]), payload.get("reason", ""),
                    parse_datetime(payload.get("occurred_at") or "") or timezone.now())
        elif kind in PAYMENT_OUTCOMES:
            # LP-96: only makes sure the notification exists; the payment
            # itself was decided synchronously by the Payment service.
            order = Order.objects.filter(reservation_ref=payload.get("reservation_ref")).first()
            if order is not None:
                notifications.on_payment(order, PAYMENT_OUTCOMES[kind],
                                         parse_datetime(payload.get("occurred_at") or "") or timezone.now())
        elif kind in DELIVERY_EVENT_STEPS:
            # LP-95: the same idempotent function delivery_steps already
            # called, so the step's notification exists exactly once.
            order = Order.objects.filter(reservation_ref=payload.get("reservation_ref")).first()
            if order is not None:
                notifications.on_delivery_step(
                    order, DELIVERY_EVENT_STEPS[kind],
                    parse_datetime(payload.get("occurred_at") or "") or timezone.now())
    return True


def ensure_group(client):
    import redis

    try:
        client.xgroup_create(settings.EVENTS_STREAM, settings.EVENTS_GROUP, id="0", mkstream=True)
    except redis.exceptions.ResponseError as error:
        if "BUSYGROUP" not in str(error):
            raise


def _text(value):
    return value.decode() if isinstance(value, bytes) else value


def consume_once(client, consumer=None, block_ms=5000, count=50):
    """Read and apply one batch: first this consumer's unacknowledged events
    (a crash before XACK), then new ones. Returns (applied, duplicates)."""
    consumer = consumer or socket.gethostname()
    applied = duplicates = 0
    for start, block in (("0", None), (">", block_ms)):
        batches = client.xreadgroup(settings.EVENTS_GROUP, consumer, {settings.EVENTS_STREAM: start},
                                    count=count, block=block) or []
        for _stream, entries in batches:
            for message_id, fields in entries:
                fields = {_text(k): _text(v) for k, v in (fields or {}).items()}
                try:
                    event_id = uuid.UUID(fields.get("event_id", ""))
                    payload = json.loads(fields.get("payload") or "{}")
                except ValueError:
                    logger.error("Skipping a malformed event %s.", _text(message_id))
                    client.xack(settings.EVENTS_STREAM, settings.EVENTS_GROUP, message_id)
                    continue
                if handle(event_id, fields.get("type", ""), payload):
                    applied += 1
                else:
                    duplicates += 1
                client.xack(settings.EVENTS_STREAM, settings.EVENTS_GROUP, message_id)
    return applied, duplicates
