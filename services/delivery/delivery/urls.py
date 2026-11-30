"""Delivery's public API, mounted at /api/.

GET /api/deliveries/{order_ref}   (customer access token)          LP-95
    The customer's own delivery: current step, the time of each step, the
    courier once the food is on its way, and an estimated arrival. Anyone
    else's delivery is 404, so a reference reveals nothing.
"""

from django.urls import path

from . import views

urlpatterns = [
    path("deliveries/<uuid:ref>", views.tracking, name="delivery-tracking"),
]
