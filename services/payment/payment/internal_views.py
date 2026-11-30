"""LP-96: Payment's internal API. Only Reservations may call it, with its
service key (payment.service_auth).

POST /internal/payments
    {"order_ref", "customer_user_id", "amount": "12.50", "currency": "USD",
     "card_number", "expiry": "MM/YY", "cvc"}
    201 the payment (status SUCCEEDED, DECLINED or FAILED, with the reason);
    200 the same payment again for the same order; 400 use_test_card /
    invalid_expiry / invalid_cvc / invalid_request (nothing recorded);
    409 order_ref_reused.
GET  /internal/payments/{order_ref}            200 the payment; 404.
POST /internal/payments/{order_ref}/refund     {"reason": "..."}
    200 the refunded payment (also when it already was); 404; 409 not_refundable.

The card number and CVC are read from the request and never stored, logged
or returned; answers carry the last 4 digits only.
"""

from django.views.decorators.cache import never_cache
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from .models import Payment
from .payments import PaymentRefused, charge, payment_data, refund
from .service_auth import internal_endpoint

CALLERS = ("reservations",)


def _body(request):
    return request.data if isinstance(request.data, dict) else None


@never_cache
@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
@internal_endpoint(CALLERS)
def payments(request):
    try:
        payment, created = charge(_body(request))
    except PaymentRefused as refused:
        return Response(refused.body, status=refused.http_status)
    return Response(payment_data(payment), status=201 if created else 200)


@never_cache
@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
@internal_endpoint(CALLERS)
def payment_detail(request, ref):
    payment = Payment.objects.filter(order_ref=ref).first()
    if payment is None:
        return Response({"code": "not_found", "detail": "No payment for this order."}, status=404)
    return Response(payment_data(payment))


@never_cache
@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
@internal_endpoint(CALLERS)
def payment_refund(request, ref):
    try:
        payment = refund(ref, (_body(request) or {}).get("reason", ""))
    except PaymentRefused as refused:
        return Response(refused.body, status=refused.http_status)
    return Response(payment_data(payment))
