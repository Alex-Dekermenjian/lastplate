"""LP-95: the restaurant moves a delivery order one step forward.

POST /api/shop/reservations/{ref}/delivery-step   (operator token)
    {"step": "ACCEPTED" | "PREPARING" | "OUT_FOR_DELIVERY" | "DELIVERED",
     "courier_name": "...", "courier_phone": "..."}   (courier: Out for delivery)
    200 the order; 400 invalid_request / courier_required; 404 not this
    shop's order; 409 steps_only_forward / not_delivery / already_cancelled /
    already_paid; 503 Marketplace or Delivery could not be reached.

The shop is always the operator's own, looked up in Marketplace from the
token; a shop or branch sent by the browser is never trusted.
"""

from django.views.decorators.cache import never_cache
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .authentication import IsOperator
from .collection import CollectionRefused
from .collection_views import owned_shop, shop_order_data
from .delivery_steps import StepRefused, advance


@never_cache
@api_view(["POST"])
@permission_classes([IsAuthenticated, IsOperator])
def delivery_step(request, ref):
    data = request.data if isinstance(request.data, dict) else {}
    try:
        shop = owned_shop(request.user.id)
        order = advance(ref, shop, data.get("step"), str(data.get("courier_name") or ""),
                        str(data.get("courier_phone") or ""))
    except CollectionRefused as error:
        return Response(error.body, status=error.status)
    except StepRefused as refused:
        return Response(refused.body, status=refused.http_status)
    return Response(shop_order_data(order))
