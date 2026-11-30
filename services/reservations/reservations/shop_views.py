"""LP-42: shop ownership and today's order selection belong to Reservations."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone
from django.views.decorators.cache import never_cache
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .authentication import IsOperator
from .marketplace_client import MarketplaceUnavailable, operator_shop
from .models import Order, Status
from .collection_views import shop_order_data
from .timers import expire_due_orders_quietly
from .sales import report


@never_cache
@api_view(["GET"])
@permission_classes([IsAuthenticated, IsOperator])
def shop_reservations(request):
    expire_due_orders_quietly()  # LP-25: overdue orders leave the Reserved list
    try:
        status, shop = operator_shop(request.user.id)
        if status == 404:
            return Response({"code": "not_found", "detail": "No shop found."}, status=404)
        if status != 200 or not isinstance(shop, dict) or type(shop.get("id")) is not int:
            raise MarketplaceUnavailable()
        branches = shop["branches"]
        if not isinstance(branches, list) or any(
            not isinstance(b, dict) or type(b.get("id")) is not int or not isinstance(b.get("name"), str)
            for b in branches
        ):
            raise MarketplaceUnavailable()
    except (MarketplaceUnavailable, KeyError):
        return Response({"code": "unavailable", "detail": "Can't load orders right now. Please try again."}, status=503)

    now = timezone.now()
    zone = ZoneInfo("Asia/Beirut")
    today = now.astimezone(zone).date()
    start = datetime.combine(today, time.min, tzinfo=zone)
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=zone)
    ids = [b["id"] for b in branches]
    orders = Order.objects.filter(shop_id=shop["id"], branch_id__in=ids,
                                  status__in=[Status.CONFIRMED, Status.COLLECTED], pick_up_by__gte=start, pick_up_by__lt=end)
    # LP-95: a Reserved delivery has no pickup deadline, so it counts until delivered.
    count = orders.filter(Q(pick_up_by__gt=now) | Q(fulfilment="DELIVERY"), status=Status.CONFIRMED).count()
    wanted_status = Status.COLLECTED if request.query_params.get("status") == "COLLECTED" else Status.CONFIRMED
    orders = orders.filter(status=wanted_status)
    branch = request.query_params.get("branch_id", "")
    if branch:
        try:
            branch_id = int(branch)
        except ValueError:
            branch_id = None
        if branch_id not in ids:
            return Response({"code": "not_found", "detail": "No such branch."}, status=404)
        orders = orders.filter(branch_id=branch_id)
    query = request.query_params.get("q", "").strip()[:150]
    if query:
        orders = orders.filter(Q(pickup_code__icontains=query) | Q(customer_first_name__icontains=query))
    rows = []
    if request.query_params.get("count_only") != "1":
        for order in orders.select_related("delivery").prefetch_related("lines").order_by("pick_up_by", "id"):
            rows.append(shop_order_data(order))
    body = {"orders": rows, "branches": branches, "count": count}
    if request.query_params.get("include_summary") == "1":
        body["summary"] = report(shop, {"from": today.isoformat(), "to": today.isoformat(),
                                       "branch": branch}, now=now)["summary"]
    return Response(body)
