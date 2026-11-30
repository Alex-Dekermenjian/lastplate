"""LP-94: Delivery's internal API. Only Reservations may call it, with its
service key (delivery.service_auth); user tokens are ignored here.

POST /internal/jobs
    {"order_ref", "shop_id", "branch_id", "customer_user_id", "address",
     "area", "phone", "notes", "fee": "2.00", "placed_at": "<ISO-8601>"}
    201 the new job; 200 the same job again (same order_ref and details);
    409 order_ref_reused (other details); 400 invalid_request.
GET  /internal/jobs/{order_ref}
    200 the job; 404 not_found.
POST /internal/jobs/{order_ref}/cancel   {"reason": "..."}
    200 the cancelled job (also when it already was); 404 not_found;
    409 too_late once it is out for delivery or delivered.
POST /internal/jobs/{order_ref}/advance   (LP-95)
    {"step": "ACCEPTED" | "PREPARING" | "OUT_FOR_DELIVERY" | "DELIVERED",
     "courier_name", "courier_phone" (needed for OUT_FOR_DELIVERY)}
    200 the job (also when it is already at that step); 404 not_found;
    409 steps_only_forward / cancelled; 400 courier_required / invalid_request.
"""

from django.views.decorators.cache import never_cache
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from .jobs import JobRefused, advance_job, cancel_job, create_job, job_data
from .models import DeliveryJob
from .service_auth import internal_endpoint

CALLERS = ("reservations",)


def _body(request):
    return request.data if isinstance(request.data, dict) else None


@never_cache
@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
@internal_endpoint(CALLERS)
def jobs(request):
    try:
        job, created = create_job(_body(request))
    except JobRefused as refused:
        return Response(refused.body, status=refused.http_status)
    return Response(job_data(job), status=201 if created else 200)


@never_cache
@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
@internal_endpoint(CALLERS)
def job_detail(request, ref):
    job = DeliveryJob.objects.filter(order_ref=ref).first()
    if job is None:
        return Response({"code": "not_found", "detail": "No delivery for this order."}, status=404)
    return Response(job_data(job))


@never_cache
@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
@internal_endpoint(CALLERS)
def job_cancel(request, ref):
    body = _body(request) or {}
    try:
        job = cancel_job(ref, body.get("reason", ""))
    except JobRefused as refused:
        return Response(refused.body, status=refused.http_status)
    return Response(job_data(job))


@never_cache
@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
@internal_endpoint(CALLERS)
def job_advance(request, ref):
    body = _body(request) or {}
    try:
        job = advance_job(ref, body.get("step"), body.get("courier_name", ""), body.get("courier_phone", ""))
    except JobRefused as refused:
        return Response(refused.body, status=refused.http_status)
    return Response(job_data(job))
