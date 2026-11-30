"""Team admins can look at delivery jobs; changes go through Reservations."""

from django.contrib import admin

from .models import DeliveryJob


@admin.register(DeliveryJob)
class DeliveryJobAdmin(admin.ModelAdmin):
    list_display = ("order_ref", "shop_id", "branch_id", "area", "status", "fee", "created_at")
    list_filter = ("status",)
    search_fields = ("order_ref",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
