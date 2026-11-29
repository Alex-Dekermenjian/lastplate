"""LP-52: "Your impact": how much food a customer saved, and how much money.

Counted only from Paid orders (status COLLECTED), using the copy of each
offer saved with the order (OrderLine), never Marketplace's current offer:

- plates saved = the quantities of the Paid orders' lines;
- money saved = for each line, (original price - price paid) x quantity.
  Lines from orders placed before LP-52 have no saved original price and
  count as saving nothing; a line is never counted as a negative saving.

The monthly total for everyone is the same sum over all customers' Paid
orders collected this calendar month (Beirut time). It holds no personal
data: no customer IDs, names or order references, only two numbers.
"""

from datetime import datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import DecimalField, ExpressionWrapper, F, Sum, Value
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from .models import OrderLine, Status

ZONE = ZoneInfo("Asia/Beirut")
ZERO = Decimal("0.00")
MONEY = DecimalField(max_digits=14, decimal_places=2)


def _money(value):
    return format((value or ZERO).quantize(Decimal("0.01")), ".2f")


def _totals(lines):
    saving = ExpressionWrapper(
        Greatest(Coalesce(F("original_unit_price"), F("unit_price")) - F("unit_price"), Value(ZERO))
        * F("quantity"),
        output_field=MONEY,
    )
    totals = lines.aggregate(plates=Coalesce(Sum("quantity"), 0),
                             money=Coalesce(Sum(saving), Value(ZERO), output_field=MONEY))
    return {"plates_saved": int(totals["plates"]), "money_saved": _money(totals["money"])}


def paid_lines():
    return OrderLine.objects.filter(order__status=Status.COLLECTED)


def month_bounds(now=None):
    """Start and end of the current calendar month in Beirut, and its first day."""
    local = timezone.localtime(now or timezone.now(), ZONE)
    first = local.date().replace(day=1)
    following = (first.replace(year=first.year + 1, month=1) if first.month == 12
                 else first.replace(month=first.month + 1))
    return datetime.combine(first, time.min, ZONE), datetime.combine(following, time.min, ZONE), first


def community_this_month(now=None):
    """Everyone's Paid orders collected this month: two numbers, nothing personal."""
    start, end, first = month_bounds(now)
    lines = paid_lines().filter(order__collected_at__gte=start, order__collected_at__lt=end)
    return {"month": first.strftime("%Y-%m"), "currency": "USD", **_totals(lines)}


def customer_impact(customer_user_id, now=None):
    totals = _totals(paid_lines().filter(order__customer_user_id=customer_user_id))
    return {"currency": "USD", **totals, "community_this_month": community_this_month(now)}
