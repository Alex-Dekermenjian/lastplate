"""
URL configuration for the Delivery service (LP-94).

https://docs.djangoproject.com/en/5.2/topics/http/urls/
"""
from django.contrib import admin
from django.urls import include, path

from config import health

urlpatterns = [
    # Team admins can look at delivery jobs.
    path("admin/", admin.site.urls),
    # Customers read their own delivery.
    path("api/", include("delivery.urls")),
    # Reservations creates and cancels jobs (service key only).
    path("internal/", include("delivery.internal_urls")),
    path("health/live/", health.LiveView.as_view(), name="health-live"),
    path("health/ready/", health.ReadyView.as_view(), name="health-ready"),
]
