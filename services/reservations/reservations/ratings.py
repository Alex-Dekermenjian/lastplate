"""LP-81: ratings after pickup.

A customer gives a Paid order 1 to 5 stars and an optional short comment:

- only the order's own customer, only once, only while the order is Paid,
  and only within 7 days of paying (the one-rating-per-order rule is also a
  database constraint, so two taps at once cannot both succeed);
- a shop's average and count come from its ratings of Paid orders only, so a
  payment that was undone takes its rating out of the numbers until the
  order is paid again;
- the admin can hide a comment: the stars still count, the words disappear
  from every public page. The comment is kept, so hiding can be undone.

Restaurants and the admin never rate: the API only lets customers in.
"""

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import IntegrityError, transaction
from django.db.models import Count, Sum
from django.utils import timezone

from .models import Order, Rating, Status

RATING_WINDOW = timedelta(days=7)
MAX_COMMENT_LENGTH = 300
# How many shops one summary call may ask about, and how many reviews a page lists.
MAX_SHOPS = 200
MAX_REVIEWS = 20
MAX_ADMIN_LISTED = 100


class RatingRefused(Exception):
    def __init__(self, code, detail, http_status):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.http_status = http_status

    @property
    def body(self):
        return {"code": self.code, "detail": self.detail}


def rating_of(order):
    """The order's rating, or None (the reverse one-to-one raises when missing)."""
    return getattr(order, "rating", None)


def rate_until(order):
    """The moment rating closes, or None while the order is not Paid."""
    if order.status != Status.COLLECTED or order.collected_at is None:
        return None
    return order.collected_at + RATING_WINDOW


def can_rate(order, now=None):
    deadline = rate_until(order)
    return deadline is not None and rating_of(order) is None and (now or timezone.now()) < deadline


def _clean_stars(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 5:
        raise RatingRefused("invalid_stars", "Choose 1 to 5 stars.", 400)
    return value


def _clean_comment(value):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise RatingRefused("invalid_comment", "The comment must be text.", 400)
    value = value.strip()
    if len(value) > MAX_COMMENT_LENGTH:
        raise RatingRefused("comment_too_long", f"Keep the comment under {MAX_COMMENT_LENGTH} characters.", 400)
    return value


def rate_order(ref, customer_user_id, stars, comment, now=None):
    """Save the customer's rating of one of their own Paid orders."""
    now = now or timezone.now()
    try:
        with transaction.atomic():
            order = (Order.objects.visible_to_users().select_for_update()
                     .filter(reservation_ref=ref, customer_user_id=customer_user_id).first())
            # Someone else's order is "not found", so a reference reveals nothing.
            if order is None:
                raise RatingRefused("not_found", "No such order.", 404)
            stars, comment = _clean_stars(stars), _clean_comment(comment)
            if order.status != Status.COLLECTED:
                raise RatingRefused("not_paid", "Only paid orders can be rated.", 409)
            if rating_of(order) is not None:
                raise RatingRefused("already_rated", "You already rated this order.", 409)
            if now >= rate_until(order):
                raise RatingRefused("rating_closed", "Ratings close 7 days after the order was paid.", 409)
            return Rating.objects.create(order=order, customer_user_id=customer_user_id, shop_id=order.shop_id,
                                         stars=stars, comment=comment, created_at=now)
    except IntegrityError:
        # Two taps at once: the other one won.
        raise RatingRefused("already_rated", "You already rated this order.", 409) from None


def rating_data(rating):
    """The customer's own rating of an order (their own comment is always shown to them)."""
    if rating is None:
        return None
    return {"ref": str(rating.ref), "stars": rating.stars, "comment": rating.comment,
            "created_at": rating.created_at.isoformat()}


def counted():
    """Ratings that count: those of orders that are Paid."""
    return Rating.objects.filter(order__status=Status.COLLECTED)


def _average(total, count):
    return float((Decimal(total) / count).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def summaries(shop_ids):
    """{shop_id: {"average": 4.3 or None, "count": 27}} for every shop asked about."""
    result = {shop_id: {"average": None, "count": 0} for shop_id in shop_ids}
    rows = counted().filter(shop_id__in=list(shop_ids)).values("shop_id").annotate(
        count=Count("id"), total=Sum("stars"))
    for row in rows:
        result[row["shop_id"]] = {"average": _average(row["total"], row["count"]), "count": row["count"]}
    return result


def public_review(rating):
    return {"ref": str(rating.ref), "stars": rating.stars, "comment": rating.comment,
            "first_name": rating.order.customer_first_name or "Customer",
            "created_at": rating.created_at.isoformat()}


def public_reviews(shop_id, limit=MAX_REVIEWS):
    """The newest comments of one shop that anyone may read (never hidden or empty)."""
    rows = (counted().filter(shop_id=shop_id, comment_hidden_at__isnull=True).exclude(comment="")
            .select_related("order")[:limit])
    return [public_review(rating) for rating in rows]


def admin_review(rating):
    return {**public_review(rating), "shop_id": rating.shop_id, "shop_name": rating.order.shop_name,
            "customer_user_id": rating.customer_user_id, "hidden": rating.comment_hidden_at is not None,
            "paid": rating.order.status == Status.COLLECTED}


def admin_reviews(limit=MAX_ADMIN_LISTED):
    """Every rating that has a comment, hidden or not, newest first."""
    rows = Rating.objects.exclude(comment="").select_related("order")[:limit]
    return [admin_review(rating) for rating in rows]


def set_hidden(ref, admin_user_id, hidden, now=None):
    """Hide (or show again) one comment. Repeating it changes nothing."""
    with transaction.atomic():
        rating = Rating.objects.select_for_update().select_related("order").filter(ref=ref).first()
        if rating is None:
            raise RatingRefused("not_found", "No such rating.", 404)
        if not rating.comment:
            raise RatingRefused("no_comment", "This rating has no comment to hide.", 409)
        if hidden and rating.comment_hidden_at is None:
            rating.comment_hidden_at = now or timezone.now()
            rating.comment_hidden_by_user_id = admin_user_id
            rating.save(update_fields=["comment_hidden_at", "comment_hidden_by_user_id"])
        elif not hidden and rating.comment_hidden_at is not None:
            rating.comment_hidden_at = None
            rating.comment_hidden_by_user_id = None
            rating.save(update_fields=["comment_hidden_at", "comment_hidden_by_user_id"])
    return rating
