"""Demo clock only: orders from "the future" are deleted when the clock moves back.

Orders are never deleted in LastPlate, with this one exception: when someone
moves the demo clock back, an order created after the new time would be an
order from the future, so it is removed completely (with its lines, history
and any strike removal) and Marketplace puts its food back on sale. It never
reappears when the clock passes that time again.

Ratings (LP-81) and notifications follow the same rule: one sent after the new time is deleted too,
even when its order is older and stays (a "10 minutes left" or "expired" notice
dated in the future would be as odd as an order from the future). The order
itself is left as it is; only orders created after the new time are removed.

An order that was Reserved at the new time but was cancelled (by the customer
or the restaurant), paid or expired only after it is Reserved again: at the new
time none of that had happened yet. Its history after that time is deleted.
Marketplace holds its food again first; if the food has been sold to someone
else meanwhile, the order keeps its status.

Marketplace is asked first. If it cannot be reached nothing is deleted, so the
stock and the orders never disagree.
"""

from django.db import connection, models, transaction
from django.db.models import Q

from . import marketplace_client
from .checkout import item_ref
from .models import DeliveryRequest, Notification, Order, OrderEvent, OrderLine, Rating, Status, StrikeRemoval, SyncState


# LP-17's database triggers refuse deletes on these tables (migration 0002).
TRIGGERS = (
    ("reservations_order", "reservations_order_no_delete"),
    ("reservations_orderline", "reservations_orderline_no_delete"),
    ("reservations_orderevent", "reservations_orderevent_no_delete"),
)


def _switch_triggers(action):
    """ENABLE or DISABLE the no-delete triggers. Inside the surrounding
    transaction, so a failure puts them back exactly as they were."""
    with connection.cursor() as cursor:
        # PostgreSQL will not ALTER a table that still has deferred foreign-key
        # checks waiting, so run them now.
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        for table, trigger in TRIGGERS:
            cursor.execute(f"ALTER TABLE {table} {action} TRIGGER {trigger}")


def _remove(queryset):
    # The models refuse delete() on purpose; this is the one deliberate bypass.
    models.QuerySet.delete(queryset)


def _open_code_taken(order, leaving, taken):
    """Would this order's pickup code clash with another open order at its branch?"""
    key = (order.branch_id, order.pickup_code)
    if key in taken:
        return True
    return Order.objects.filter(branch_id=order.branch_id, pickup_code=order.pickup_code).exclude(
        pk=order.pk).exclude(pk__in=leaving).filter(
        Q(status__in=[Status.PROCESSING, Status.CONFIRMED])
        | Q(status=Status.COLLECTED, sync_state=SyncState.CONSUME_PENDING, consumption_started_at__isnull=True)
    ).exists()


def _status_at(order, since):
    """The status the order had at `since`, from its history ("" if unknown)."""
    status = ""
    for event in sorted(order.events.all(), key=lambda e: (e.created_at, e.pk)):
        if event.created_at <= since:
            status = event.to_status
    return status


def _reserved_at(since, leaving):
    """Orders placed at or before `since` that were Reserved at `since` and
    changed after it (cancelled, paid, expired, or paid and undone).
    Returns (orders Marketplace must hold the food of again, orders whose
    history only needs cleaning because they are Reserved already)."""
    changed = Order.objects.filter(created_at__lte=since, events__created_at__gt=since).distinct().order_by(
        "pk").prefetch_related("lines", "events")
    ask, clean, taken = [], [], set()
    for order in changed:
        if _status_at(order, since) != Status.CONFIRMED:
            continue
        if order.status == Status.CONFIRMED:
            clean.append(order)
        elif order.status in (Status.CANCELLED, Status.EXPIRED, Status.COLLECTED) and order.lines.all() \
                and not _open_code_taken(order, leaving, taken):
            taken.add((order.branch_id, order.pickup_code))
            ask.append(order)
    return ask, clean


def rewind(since):
    """Delete every order, and every notification, created after `since`; and
    make every order that was Reserved at `since` and cancelled, paid or
    expired after it Reserved again.
    Returns (orders deleted, allocations removed, orders Reserved again).
    Raises marketplace_client.MarketplaceUnavailable, changing nothing here."""
    rows = list(Order.objects.filter(created_at__gt=since).values_list("id", "reservation_ref"))
    ids = [pk for pk, _ref in rows]
    allocations = marketplace_client.demo_rewind(since, [ref for _pk, ref in rows])

    # The deleted orders' food is back on sale now, so what is left can be held again.
    ask, clean = _reserved_at(since, ids)
    restored = [order.pk for order in clean]
    if ask:
        answers = marketplace_client.demo_restore(
            [[item_ref(order, line.listing_id) for line in order.lines.all()] for order in ask])
        restored += [order.pk for order, held in zip(ask, answers) if held]

    with transaction.atomic():
        _switch_triggers("DISABLE")
        _remove(Notification.objects.filter(Q(order_id__in=ids) | Q(created_at__gt=since)))
        # LP-81: a rating given after the new time was never given (and the order it
        # belongs to may be about to go, or to be unpaid).
        _remove(Rating.objects.filter(Q(order_id__in=ids) | Q(created_at__gt=since)))
        _remove(StrikeRemoval.objects.filter(Q(order_id__in=ids) | Q(order_id__in=restored)))
        _remove(OrderEvent.objects.filter(order_id__in=ids))
        _remove(OrderEvent.objects.filter(order_id__in=restored, created_at__gt=since))
        _remove(OrderLine.objects.filter(order_id__in=ids))
        # LP-94: a delivery order's address row is never deleted otherwise, and it blocks the order's delete.
        _remove(DeliveryRequest.objects.filter(order_id__in=ids))
        _remove(Order.objects.filter(id__in=ids))
        # Past change_status on purpose: none of it has happened yet.
        models.QuerySet.update(
            Order.objects.filter(pk__in=restored).exclude(status=Status.CONFIRMED),
            status=Status.CONFIRMED, sync_state=SyncState.SYNCED, cancelled_by="", cancel_reason="",
            collected_at=None, consumption_started_at=None)
        _switch_triggers("ENABLE")
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")
    return len(ids), allocations, len(restored)
