"""LP-52: the customer's "Your impact" page.

Reservations counts it from the customer's Paid orders (plates saved, and
money saved: original price minus the price paid, from the copy of each
offer saved with the order) and adds everyone's total for this month, with
no personal data. This frontend only calls that API and formats the numbers.
"""

from django.shortcuts import render
from django.views.decorators.http import require_GET

from . import services
from .account_views import authenticated_call, customer_required
from .services import ServiceUnavailable

IMPACT_UNAVAILABLE = "Can't load your impact right now, please try again."
TEMPLATE = "frontend/your_impact.html"


def _totals(data):
    """{"plates_saved": int, "money_saved": "0.00"} or None if malformed."""
    if not isinstance(data, dict):
        return None
    plates, money = data.get("plates_saved"), data.get("money_saved")
    if isinstance(plates, bool) or not isinstance(plates, int) or plates < 0 or not isinstance(money, str):
        return None
    return {"plates_saved": plates, "money_saved": money}


@require_GET
@customer_required
def your_impact(request):
    try:
        status, data = authenticated_call(request, services.my_impact)
    except ServiceUnavailable:
        return render(request, TEMPLATE, {"unavailable": IMPACT_UNAVAILABLE}, status=503)
    mine = _totals(data) if status == 200 else None
    if mine is None:
        return render(request, TEMPLATE, {"unavailable": IMPACT_UNAVAILABLE}, status=502)
    community = _totals(data.get("community_this_month"))
    return render(request, TEMPLATE, {"impact": mine, "community": community})
