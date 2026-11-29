"""LP-86: delete the cached public pages whenever what they show changes.

Signals catch every path that saves these models: the owner's API, the admin
API, Django admin, the internal stock API and management commands. The one
bulk update that skips signals (photo_effects.sync_blurred_photo) calls
public_cache itself. Each handler only names keys; the delete runs after
the transaction commits (public_cache.invalidate).
"""

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from . import public_cache
from .models import Allocation, Branch, Listing, Shop, StockAdjustment


@receiver(post_save, sender=Listing, dispatch_uid="lp86-listing-save")
@receiver(post_delete, sender=Listing, dispatch_uid="lp86-listing-delete")
def listing_changed(sender, instance, **kwargs):
    # Publish, edit, photo, take-down, sold out, removal by the admin.
    public_cache.invalidate_shop(instance.shop_id)


@receiver(post_save, sender=Shop, dispatch_uid="lp86-shop-save")
@receiver(post_delete, sender=Shop, dispatch_uid="lp86-shop-delete")
def shop_changed(sender, instance, **kwargs):
    # Approval, suspension and profile changes (name, logo, contact).
    public_cache.invalidate_shop(instance.pk)


@receiver(post_save, sender=Branch, dispatch_uid="lp86-branch-save")
@receiver(post_delete, sender=Branch, dispatch_uid="lp86-branch-delete")
def branch_changed(sender, instance, **kwargs):
    public_cache.invalidate_shop(instance.shop_id)


def _listing_shop(listing_id):
    return Listing.objects.filter(pk=listing_id).values_list("shop_id", flat=True).first()


@receiver(post_save, sender=StockAdjustment, dispatch_uid="lp86-stock-save")
@receiver(post_delete, sender=StockAdjustment, dispatch_uid="lp86-stock-delete")
@receiver(post_save, sender=Allocation, dispatch_uid="lp86-allocation-save")
@receiver(post_delete, sender=Allocation, dispatch_uid="lp86-allocation-delete")
def stock_changed(sender, instance, **kwargs):
    # Free units changed: a stock adjustment, or a reservation holding,
    # releasing, consuming or shop-cancelling units.
    public_cache.invalidate_shop(_listing_shop(instance.listing_id))
