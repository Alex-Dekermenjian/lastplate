"""
URL configuration for the Payment service (LP-96).

https://docs.djangoproject.com/en/5.2/topics/http/urls/
"""
from django.contrib import admin
from django.urls import include, path

from config import health

urlpatterns = [
    # Team admins can look at payments (last 4 digits only).
    path("admin/", admin.site.urls),
    # Reservations charges and refunds (service key only).
    path("internal/", include("payment.internal_urls")),
    path("health/live/", health.LiveView.as_view(), name="health-live"),
    path("health/ready/", health.ReadyView.as_view(), name="health-ready"),
]
