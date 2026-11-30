"""Team admins can look at payments (last 4 digits only); never change them."""

from django.contrib import admin

from .models import Payment


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ("transaction_id", "order_ref", "amount", "currency", "card_last4", "status", "created_at")
    list_filter = ("status",)
    search_fields = ("transaction_id", "order_ref")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
