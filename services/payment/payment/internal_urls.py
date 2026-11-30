"""LP-96: internal endpoints, mounted at /internal/ (Reservations only)."""

from django.urls import path

from . import internal_views

urlpatterns = [
    path("payments", internal_views.payments, name="internal-payments"),
    path("payments/<uuid:ref>", internal_views.payment_detail, name="internal-payment"),
    path("payments/<uuid:ref>/refund", internal_views.payment_refund, name="internal-payment-refund"),
]
