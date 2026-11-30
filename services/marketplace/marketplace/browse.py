"""LP-13: Which offers the public marketplace may show.

An offer is visible only while it is reservable (database-design.md §9):
- the listing is PUBLISHED (not a draft, not withdrawn),
- its shop is APPROVED,
- its pickup window is open: it has started and has not ended yet, and
- it has free units, as calculated by stock.free_quantity(). (LP-69: the
  public browse list also includes sold-out offers, marked as sold out, until
  their pickup window ends; they are never reservable.)

A restaurant may publish an offer before its window opens; customers do not
see it (and cannot reserve it) until pickup_start, and it leaves the site for
good at pickup_end even if units are left.

Shop details come from one extra query for the whole page, never one query
per listing.
"""

from django.db.models import Count, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import Listing, Shop
from .stock import free_quantity, with_committed


def _approved_shops():
    # LP-60: a suspended restaurant and all its offers leave the site.
    return Shop.objects.filter(
        approval_status=Shop.ApprovalStatus.APPROVED,
        suspended_at__isnull=True,
    )


def _open_listings(now):
    # LP-68: each offer's branch comes in the same query. LP-20: and so do
    # its held and sold units, so free stock needs no extra query per offer.
    return with_committed(Listing.objects.select_related("branch").filter(
        status=Listing.Status.PUBLISHED,
        pickup_start__lte=now,
        pickup_end__gt=now,
        shop_id__in=_approved_shops().values("id"),
    ))


def _with_shops(listings):
    """Pair each listing with its shop, using one query for all shops.

    The shop is re-checked here, so a shop rejected between the two queries
    is still left out.
    """
    # LP-68: and how many branches each has, in the same query.
    shops = _approved_shops().annotate(
        active_branch_count=Count("branches", filter=Q(branches__removed_at__isnull=True)),
    ).in_bulk({listing.shop_id for listing in listings})

    return [
        (listing, shops[listing.shop_id])
        for listing in listings
        if listing.shop_id in shops
    ]


def visible_listings(now=None, shop_id=None, include_sold_out=False):
    """Every offer customers can browse, with its shop, ending soonest first.

    LP-39: shop_id limits the result to one restaurant's offers.
    LP-69: include_sold_out also lists offers whose units are all taken while
    their pickup window is still open, so the browse page can show them at the
    bottom with a "Sold out" label. They still cannot be opened or reserved.
    """
    now = now or timezone.now()

    open_listings = _open_listings(now)
    if shop_id is not None:
        open_listings = open_listings.filter(shop_id=shop_id)

    listings = [
        listing
        for listing in open_listings.order_by("pickup_end", "id")
        if include_sold_out or free_quantity(listing) > 0
    ]

    return _with_shops(listings)


def without_ended_offers(items, now=None):
    """LP-69: the listed offers whose pickup window has not ended yet.

    The public list is cached for up to a minute (LP-86), so an offer can end
    while it is still in the stored copy. This drops it at read time. An item
    whose end can't be read is kept: Marketplace never stores one like that.
    """
    now = now or timezone.now()
    kept = []
    for item in items:
        ends = item.get("pickup_end") if isinstance(item, dict) else None
        ends = parse_datetime(ends) if isinstance(ends, str) else ends
        if ends is not None and ends <= now:
            continue
        kept.append(item)
    return kept


def visible_shop(pk):
    """LP-39: an approved restaurant customers may open, or None. Pending and
    rejected restaurants look the same as missing ones."""
    return _approved_shops().filter(pk=pk).first()


def visible_listing(pk, now=None):
    """One browsable offer with its shop, or None if customers cannot see it."""
    now = now or timezone.now()

    listing = _open_listings(now).filter(pk=pk).first()

    if listing is None or free_quantity(listing) <= 0:
        return None

    paired = _with_shops([listing])
    return paired[0] if paired else None
