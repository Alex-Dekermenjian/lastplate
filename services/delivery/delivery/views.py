"""LP-95: the customer's delivery tracking (see urls.py)."""

from django.views.decorators.cache import never_cache
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .authentication import IsCustomer
from .jobs import tracking_data
from .models import DeliveryJob


@never_cache
@api_view(["GET"])
@permission_classes([IsAuthenticated, IsCustomer])
def tracking(request, ref):
    job = DeliveryJob.objects.filter(order_ref=ref, customer_user_id=request.user.id).first()
    if job is None:
        return Response({"code": "not_found", "detail": "No such delivery."}, status=404)
    return Response(tracking_data(job))
