
import re
from datetime import datetime, timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone
from rest_framework import serializers

from .branch_service import active_branches, ensure_first_branch, live_offers
from .image_validators import validate_listing_photo
from .logo_processing import prepare_logo
from .models import MAX_BRANCHES, Branch, Listing, Shop, StockAdjustment
from .photo_effects import customer_photo_path, sync_blurred_photo
from .stock import (
    committed_quantity as calculate_committed_quantity,
    free_quantity as calculate_free_quantity,
    held_quantity as calculate_held_quantity,
    sold_quantity as calculate_sold_quantity,
)
from .validators import LASTBAG as LASTBAG_KIND, validate_listing_data


# LP-8: Public contact must be a valid phone number.
PHONE_CHARACTERS = re.compile(r"\+?[0-9 ()./-]+")


def validate_public_contact(value):
    if not PHONE_CHARACTERS.fullmatch(value):
        raise serializers.ValidationError(
            "Enter a phone number using digits, spaces, +, -, "
            "brackets or dots, for example +961 1 234 567."
        )

    digits = re.sub(r"\D", "", value)

    if not 7 <= len(digits) <= 15:
        raise serializers.ValidationError(
            "Enter a full phone number with 7 to 15 digits, "
            "for example +961 1 234 567."
        )

    if len(set(digits)) == 1:
        raise serializers.ValidationError(
            "Enter a real phone number customers can call."
        )

    return value


# LP-7 and LP-8: Reject protected or unknown input fields.
class RejectUnknownFieldsMixin:
    def to_internal_value(self, data):
        unexpected = sorted(set(data) - set(self.fields))

        if unexpected:
            raise serializers.ValidationError(
                {
                    name: ["This field is not allowed."]
                    for name in unexpected
                }
            )

        return super().to_internal_value(data)


# LP-7: Shop creation
class ShopCreateSerializer(
    RejectUnknownFieldsMixin,
    serializers.Serializer,
):
    """
    Only the shop name can be supplied during creation.
    Ownership and approval come from the server.
    """

    name = serializers.CharField(max_length=150)


# LP-37: Restaurant images use the LP-11 checks (JPEG or PNG, at most 5 MB,
# checked by content rather than by file name).
def validate_shop_image(value):
    try:
        validate_listing_photo(value)
    except ValidationError as exc:
        raise serializers.ValidationError(exc.messages)

    return value


class LogoField(serializers.FileField):
    """LP-66: checks the uploaded logo like any shop image, then tidies it
    into the square badge image the website shows (logo_processing)."""

    def to_internal_value(self, data):
        uploaded = super().to_internal_value(data)
        validate_shop_image(uploaded)
        return prepare_logo(uploaded)


# LP-37: Optional map position. A map pin can fill these in later.
COORDINATE = {
    "max_digits": 9,
    "decimal_places": 6,
    "required": False,
    "allow_null": True,
}
SEND_BOTH_COORDINATES = "Enter both latitude and longitude, or leave both empty."


def validate_coordinate_pair(attrs):
    if (attrs.get("latitude") is None) != (attrs.get("longitude") is None):
        raise serializers.ValidationError(
            {"longitude": [SEND_BOTH_COORDINATES]}
        )


def image_url(image):
    return image.url if image else None


# LP-8: Shop profile editing
class ShopProfileSerializer(
    RejectUnknownFieldsMixin,
    serializers.Serializer,
):
    """
    Shop operators may update profile information,
    but cannot change approval or ownership fields.
    """

    name = serializers.CharField(
        min_length=2,
        max_length=150,
        required=False,
    )

    address = serializers.CharField(
        min_length=5,
        max_length=255,
        required=False,
    )

    area = serializers.CharField(
        min_length=2,
        max_length=100,
        required=False,
    )

    public_contact = serializers.CharField(
        max_length=32,
        required=False,
        validators=[validate_public_contact],
    )

    # LP-37: category, map position and images can be changed later too.
    category = serializers.ChoiceField(
        choices=Shop.Category.choices,
        required=False,
    )
    latitude = serializers.DecimalField(
        min_value=-90, max_value=90, **COORDINATE,
    )
    longitude = serializers.DecimalField(
        min_value=-180, max_value=180, **COORDINATE,
    )
    photo = serializers.FileField(
        required=False,
        validators=[validate_shop_image],
    )
    logo = LogoField(required=False)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError(
                "Send at least one profile field to change."
            )

        # Coordinates change together, so a pin is never half moved.
        if ("latitude" in attrs) != ("longitude" in attrs):
            raise serializers.ValidationError(
                {"longitude": [SEND_BOTH_COORDINATES]}
            )
        validate_coordinate_pair(attrs)

        return attrs


# LP-7 and LP-8: Shop details
class ShopSerializer(serializers.ModelSerializer):

    profile_complete = serializers.BooleanField(
        read_only=True
    )
    application_sent = serializers.BooleanField(read_only=True)
    photo_display = serializers.SerializerMethodField()
    logo_display = serializers.SerializerMethodField()
    # LP-68: the restaurant's active branches, main branch first.
    branches = serializers.SerializerMethodField()

    def get_branches(self, obj):
        return BranchSerializer(active_branches(obj), many=True).data

    class Meta:
        model = Shop

        fields = [
            "id",
            "operator_user_id",
            "name",
            "address",
            "area",
            "public_contact",
            "category",
            "latitude",
            "longitude",
            "photo_display",
            "logo_display",
            "approval_status",
            "rejection_reason",
            "profile_complete",
            "application_sent",
            "conditions_accepted_at",
            "branches",
            # LP-45: how many times the owner asked for review again.
            "review_requests",
            "created_at",
            "updated_at",
            # LP-60: suspended by the LastPlate admin, and why.
            "suspended_at",
            "suspension_reason",
        ]

        read_only_fields = fields

    def get_photo_display(self, obj):
        return image_url(obj.photo)

    def get_logo_display(self, obj):
        return image_url(obj.logo)


# LP-37: The restaurant's request to join LastPlate, sent once all three
# steps are filled in. Ownership and approval come from the server.
class ShopApplicationSerializer(
    RejectUnknownFieldsMixin,
    serializers.Serializer,
):
    # Step 1: restaurant info
    name = serializers.CharField(min_length=2, max_length=150)
    category = serializers.ChoiceField(choices=Shop.Category.choices)
    public_contact = serializers.CharField(
        max_length=32,
        validators=[validate_public_contact],
    )

    # Step 2: location
    address = serializers.CharField(min_length=5, max_length=255)
    area = serializers.CharField(min_length=2, max_length=100)
    latitude = serializers.DecimalField(
        min_value=-90, max_value=90, **COORDINATE,
    )
    longitude = serializers.DecimalField(
        min_value=-180, max_value=180, **COORDINATE,
    )
    # LP-68: the first branch's name (default: its area) and up to two more
    # branches, sent as JSON because the request is multipart.
    branch_name = serializers.CharField(max_length=100, required=False, allow_blank=True)
    other_branches = serializers.JSONField(required=False)

    def validate_other_branches(self, value):
        if value in (None, ""):
            return []
        if not isinstance(value, list) or len(value) > MAX_BRANCHES - 1:
            raise serializers.ValidationError(f"Send at most {MAX_BRANCHES - 1} other branches.")
        branches = BranchInputSerializer(data=value, many=True)
        if not branches.is_valid():
            raise serializers.ValidationError(branches.errors)
        return branches.validated_data

    # Step 3: photos and conditions
    photo = serializers.FileField(
        required=False,
        validators=[validate_shop_image],
    )
    logo = LogoField(required=False)
    accept_conditions = serializers.BooleanField()

    def __init__(self, *args, shop=None, **kwargs):
        # The owner's existing shop, if any. A cover photo it already has
        # need not be sent again.
        self.shop = shop
        super().__init__(*args, **kwargs)

    def validate_accept_conditions(self, value):
        if value is not True:
            raise serializers.ValidationError(
                "Tick the box to accept LastPlate's conditions for restaurants."
            )

        return value

    def validate(self, attrs):
        validate_coordinate_pair(attrs)

        if not attrs.get("photo") and not (self.shop and self.shop.photo):
            raise serializers.ValidationError(
                {"photo": ["Add a cover photo of your restaurant."]}
            )

        # LP-68: every branch needs its own name ("Hamra", "Achrafieh").
        first = (attrs.get("branch_name") or "").strip() or attrs.get("area", "").strip()
        names = [first, *(branch["name"] for branch in attrs.get("other_branches") or [])]
        if len({name.strip().lower() for name in names}) != len(names):
            raise serializers.ValidationError(
                {"other_branches": ["Give each branch a different name."]}
            )

        return attrs


# LP-68: Branches
class BranchInputSerializer(RejectUnknownFieldsMixin, serializers.Serializer):
    """What an owner sends to add or change a branch."""

    name = serializers.CharField(min_length=2, max_length=100)
    address = serializers.CharField(min_length=5, max_length=255)
    area = serializers.CharField(min_length=2, max_length=100)
    # LP-29: when the branch closes, Lebanon time ("22:00"). Optional; null clears it.
    closing_time = serializers.TimeField(required=False, allow_null=True)
    # LP-94: delivery on/off, its fee (null clears it) and the places it
    # delivers to. All optional; a branch that delivers needs a fee and an area.
    delivery_enabled = serializers.BooleanField(required=False)
    delivery_fee = serializers.DecimalField(max_digits=6, decimal_places=2, min_value=0, max_value=100,
                                            required=False, allow_null=True)
    delivery_areas = serializers.ListField(
        child=serializers.CharField(min_length=2, max_length=100), required=False, max_length=80)


class BranchSerializer(serializers.ModelSerializer):
    """A branch as its owner sees it, with what blocks removing it."""

    draft_offers = serializers.SerializerMethodField()
    live_offers = serializers.SerializerMethodField()

    def get_draft_offers(self, obj):
        return obj.listings.filter(status=Listing.Status.DRAFT).count()

    def get_live_offers(self, obj):
        return live_offers(obj).count()

    class Meta:
        model = Branch
        fields = ["id", "name", "address", "area", "position", "closing_time", "draft_offers", "live_offers",
                  # LP-94
                  "delivery_enabled", "delivery_fee", "delivery_areas"]
        read_only_fields = fields


class PublicBranchSerializer(serializers.ModelSerializer):
    class Meta:
        model = Branch
        fields = ["id", "name", "address", "area"]
        read_only_fields = fields


def branch_payload(listing):
    """The branch an offer is at, for every page that shows the offer."""
    branch = getattr(listing, "branch", None)
    if branch is None:
        return None
    return {"id": branch.id, "name": branch.name, "address": branch.address, "area": branch.area}


def delivery_payload(branch):
    """LP-94: whether the offer's branch delivers, for how much and where.
    Checkout (Reservations) takes the fee and the areas from here, never
    from the browser."""
    enabled = bool(branch is not None and branch.delivery_enabled and branch.delivery_fee is not None
                   and branch.delivery_areas)
    return {
        "enabled": enabled,
        "fee": str(branch.delivery_fee) if enabled else None,
        "areas": list(branch.delivery_areas or []) if enabled else [],
    }


# LP-11: How optional listing details are shown. Missing ingredient or
# allergen information displays "Unknown".
class ListingDisplayMixin(serializers.Serializer):

    ingredients_display = serializers.SerializerMethodField()
    allergens_display = serializers.SerializerMethodField()
    photo_display = serializers.SerializerMethodField()

    # LP-12: Units not committed to reservations.
    free_quantity = serializers.SerializerMethodField()

    def get_free_quantity(self, obj):
        return calculate_free_quantity(obj)

    def get_ingredients_display(self, obj):
        if obj.ingredients and obj.ingredients.strip():
            return obj.ingredients.strip()
        return "Unknown"

    def get_allergens_display(self, obj):
        if obj.allergens and obj.allergens.strip():
            return obj.allergens.strip()
        return "Unknown"

    def get_photo_display(self, obj):
        if obj.photo:
            return obj.photo.url
        return None


# LP-38: LastBags
# LP-54: blurring keeps a surprise bag a surprise; an item shows its food.
EFFECT_ONLY_FOR_LASTBAGS = "Only a LastBag's photo can be blurred. A specific item shows its photo as it is."

KIND_IS_FIXED = (
    "An offer can't change between LastBag and specific item. "
    "Create a new offer instead."
)


def lastbag_title(shop):
    category = getattr(shop, "category", "")

    if category and category != Shop.Category.OTHER:
        return f"{category} surprise bag"

    return "Surprise bag"


BRANCH_NOT_YOURS = "Choose one of your restaurant's branches."


# LP-29: pickup should end by the time the branch closes.
def closing_moment(branch, pickup_start, pickup_end):
    """When the branch closes on the offer's pickup day, or None when the
    branch has no closing time. The day is the pickup start's (Lebanon time);
    a closing time at or before the start (for example 01:00 for a start at
    20:00) means the branch closes after midnight, so the next day."""
    if branch is None or branch.closing_time is None or pickup_end is None:
        return None
    start = timezone.localtime(pickup_start or pickup_end)
    closing = timezone.make_aware(datetime.combine(start.date(), branch.closing_time))
    if pickup_start is not None and closing <= start:
        closing += timedelta(days=1)
    return closing


def after_closing_message(branch, pickup_end, closing):
    end = timezone.localtime(pickup_end)
    return (
        f"Pickup ends at {end:%H:%M}, after {branch.name} closes at {closing:%H:%M}. "
        "Confirm that customers can still pick up then, or choose an earlier pickup end."
    )


# LP-10 and LP-11: Food listings (shop operator view)
class ListingSerializer(ListingDisplayMixin, serializers.ModelSerializer):

    # LP-68: the branch the offer is at. Its pickup address is the branch's.
    branch = serializers.PrimaryKeyRelatedField(
        queryset=Branch.objects.all(), required=False,
        error_messages={"does_not_exist": BRANCH_NOT_YOURS, "incorrect_type": BRANCH_NOT_YOURS},
    )
    branch_details = serializers.SerializerMethodField()

    # LP-29: what happened to the units posted: reserved (held for orders not
    # picked up yet), sold (picked up), and both together, which stock can
    # never go below. "left" is free_quantity.
    reserved_quantity = serializers.SerializerMethodField()
    sold_quantity = serializers.SerializerMethodField()
    committed_quantity = serializers.SerializerMethodField()

    # LP-29: the owner confirms a pickup end after the branch's closing time.
    confirm_after_closing = serializers.BooleanField(write_only=True, required=False, default=False)

    def get_branch_details(self, obj):
        details = branch_payload(obj)
        if details is not None:
            closing = obj.branch.closing_time
            details["closing_time"] = closing.strftime("%H:%M") if closing else None
        return details

    def get_reserved_quantity(self, obj):
        return calculate_held_quantity(obj)

    def get_sold_quantity(self, obj):
        return calculate_sold_quantity(obj)

    def get_committed_quantity(self, obj):
        return calculate_committed_quantity(obj)

    class Meta:
        model = Listing

        fields = [
            "id",
            "kind",
            "title",
            "description",
            "category",
            "typical_contents",
            "photo",
            "photo_display",
            # LP-54: how customers see the photo (NORMAL, BLURRED or MAGIC).
            "photo_effect",
            "ingredients",
            "allergens",
            "ingredients_display",
            "allergens_display",
            "original_price",
            "discounted_price",
            "total_quantity",
            # LP-84: most units one customer may reserve (null = no limit).
            "max_per_customer",
            "free_quantity",
            "reserved_quantity",
            "sold_quantity",
            "committed_quantity",
            "pickup_address",
            "pickup_start",
            "pickup_end",
            "status",
            "branch",
            "branch_details",
            "confirm_after_closing",
            "created_at",
            "updated_at",
            # LP-60: removed by the LastPlate admin, and why.
            "removed_at",
            "removal_reason",
        ]

        read_only_fields = [
            "id",
            "status",
            "created_at",
            "updated_at",
            "removed_at",
            "removal_reason",
        ]

    # LP-14: Reject, rather than silently drop, unknown and read-only fields
    # (for example terms_revision, first_reserved_at or free_quantity).
    def to_internal_value(self, data):
        writable = {
            name for name, field in self.fields.items()
            if not field.read_only
        }
        unexpected = sorted(set(data) - writable)

        if unexpected:
            raise serializers.ValidationError(
                {name: ["This field is not allowed."] for name in unexpected}
            )

        return super().to_internal_value(data)

    def save(self, **kwargs):
        # LP-54: a Blurred or Magic offer always has its blurred copy, made
        # again when the photo changes; a Normal one has none.
        photo_changed = "photo" in self.validated_data
        listing = super().save(**kwargs)
        return sync_blurred_photo(listing, photo_changed=photo_changed)

    def validate_photo(self, value):
        if value:
            try:
                validate_listing_photo(value)
            except ValidationError as exc:
                raise serializers.ValidationError(exc.messages)

        return value

    def validate(self, attrs):
        # LP-38: A draft stays the kind it was created as.
        if (
            self.instance is not None
            and "kind" in attrs
            and attrs["kind"] != self.instance.kind
        ):
            raise serializers.ValidationError(
                {"kind": [KIND_IS_FIXED]}
            )

        # LP-54: only a LastBag can have a Blurred or Magic photo.
        kind = attrs.get("kind") or getattr(self.instance, "kind", None) or Listing.Kind.ITEM
        effect = attrs.get("photo_effect") or getattr(self.instance, "photo_effect", None)
        if kind != LASTBAG_KIND and effect not in (None, Listing.PhotoEffect.NORMAL):
            raise serializers.ValidationError({"photo_effect": [EFFECT_ONLY_FOR_LASTBAGS]})

        data = {}

        fields = [
            "kind",
            "title",
            "original_price",
            "discounted_price",
            "total_quantity",
            "max_per_customer",
            "pickup_start",
            "pickup_end",
        ]

        for field in fields:
            if field in attrs:
                data[field] = attrs[field]
            elif self.instance is not None:
                data[field] = getattr(self.instance, field)
            else:
                data[field] = None

        try:
            validate_listing_data(
                original_price=data["original_price"],
                discounted_price=data["discounted_price"],
                stock=data["total_quantity"],
                pickup_start=data["pickup_start"],
                pickup_end=data["pickup_end"],
                publishing=False,
                kind=data["kind"],
                max_per_customer=data["max_per_customer"],
            )
        except ValidationError as exc:
            raise serializers.ValidationError(
                exc.message_dict
            )

        # LP-38: The LastBag form has no title, so the bag is named after
        # the restaurant's category, for example "Bakery surprise bag".
        if data["kind"] == LASTBAG_KIND and not (data["title"] or "").strip():
            attrs["title"] = lastbag_title(self.context.get("shop"))

        confirmed = attrs.pop("confirm_after_closing", False)
        self._resolve_branch(attrs)
        self._check_closing_time(attrs, data, confirmed)
        return attrs

    def _check_closing_time(self, attrs, data, confirmed):
        """LP-29: a pickup end after the branch closes needs the owner's
        confirm. Only checked when the pickup end or branch is new or
        changed, so saving an unrelated change never asks again."""
        branch = attrs.get("branch") or getattr(self.instance, "branch", None)
        if self.instance is not None and (
            data["pickup_end"] == self.instance.pickup_end
            and data["pickup_start"] == self.instance.pickup_start
            and getattr(branch, "pk", None) == self.instance.branch_id
        ):
            return
        closing = closing_moment(branch, data["pickup_start"], data["pickup_end"])
        if closing is not None and data["pickup_end"] > closing and not confirmed:
            raise serializers.ValidationError({
                "confirm_after_closing": [after_closing_message(branch, data["pickup_end"], closing)],
            })

    def _resolve_branch(self, attrs):
        """LP-68: an offer is at one of its restaurant's active branches, and
        its pickup address is that branch's. A new offer with no branch goes
        to the main branch; an older offer without one keeps its address."""
        shop = self.context.get("shop")
        branch = attrs.get("branch")

        if branch is not None:
            if shop is None or branch.shop_id != shop.id or branch.removed_at is not None:
                raise serializers.ValidationError({"branch": [BRANCH_NOT_YOURS]})
        elif self.instance is not None:
            branch = self.instance.branch
        elif shop is not None:
            branch = ensure_first_branch(shop)
            attrs["branch"] = branch

        if branch is not None:
            attrs["pickup_address"] = branch.address


# LP-13: Public marketplace. Only what customers need; never the operator's
# user ID or sign-in email (the Shop model does not store the email at all).
class PublicShopSerializer(serializers.ModelSerializer):

    class Meta:
        model = Shop
        # LP-39: id links an offer to its restaurant page.
        fields = ["id", "name", "area", "public_contact"]
        read_only_fields = fields


# LP-39: A restaurant's own page, with the category and cover photo the
# owner gave in their LP-37 request (category is "Other" unless chosen).
class PublicShopDetailSerializer(PublicShopSerializer):

    address = serializers.CharField(read_only=True)
    category = serializers.SerializerMethodField()
    photo_display = serializers.SerializerMethodField()
    # LP-66: the logo from the LP-37 request, shown as a round badge.
    logo_display = serializers.SerializerMethodField()

    def get_category(self, obj):
        return getattr(obj, "category", "") or ""

    def get_photo_display(self, obj):
        photo = getattr(obj, "photo", None)
        return photo.url if photo else None

    def get_logo_display(self, obj):
        return image_url(obj.logo)

    # LP-68: the customer picks a branch and sees its food.
    branches = serializers.SerializerMethodField()

    def get_branches(self, obj):
        return PublicBranchSerializer(obj.branches.filter(removed_at__isnull=True), many=True).data

    class Meta(PublicShopSerializer.Meta):
        fields = [*PublicShopSerializer.Meta.fields, "address", "category", "photo_display", "logo_display", "branches"]
        read_only_fields = fields


# LP-37: The restaurant shown with each public offer, with its category,
# cover photo and logo.
class PublicShopCardSerializer(PublicShopSerializer):

    photo_display = serializers.SerializerMethodField()
    logo_display = serializers.SerializerMethodField()
    # LP-68: browse loads this with the shops (browse._with_shops).
    branch_count = serializers.SerializerMethodField()

    def get_branch_count(self, obj):
        count = getattr(obj, "active_branch_count", None)
        if count is None:
            count = obj.branches.filter(removed_at__isnull=True).count()
        return count

    def get_photo_display(self, obj):
        return image_url(obj.photo)

    def get_logo_display(self, obj):
        return image_url(obj.logo)

    class Meta(PublicShopSerializer.Meta):
        fields = [
            *PublicShopSerializer.Meta.fields,
            "category",
            "photo_display",
            "logo_display",
            "branch_count",
        ]
        read_only_fields = fields


class PublicListingSerializer(ListingDisplayMixin, serializers.ModelSerializer):
    """
    A browsable offer. The view passes the already-loaded shops in
    context["shops"] ({shop_id: Shop}), so no query runs per listing.
    """

    shop = serializers.SerializerMethodField()

    # LP-54: for a Blurred or Magic offer only the blurred copy's address is
    # ever sent, never the original's.
    def get_photo_display(self, obj):
        return customer_photo_path(obj)

    # LP-38: Customers never see a LastBag's exact contents, only what it
    # usually holds (typical_contents).
    def get_ingredients_display(self, obj):
        if obj.kind == LASTBAG_KIND:
            return "Changes daily"
        return super().get_ingredients_display(obj)

    def get_shop(self, obj):
        shop = self.context["shops"][obj.shop_id]
        return PublicShopCardSerializer(shop).data

    # LP-68: where to pick up: the branch, shown as "ZWZ · Hamra".
    branch = serializers.SerializerMethodField()

    def get_branch(self, obj):
        return branch_payload(obj)

    # LP-94: whether this offer's branch delivers, its fee and its areas.
    delivery = serializers.SerializerMethodField()

    def get_delivery(self, obj):
        return delivery_payload(getattr(obj, "branch", None))

    class Meta:
        model = Listing
        fields = [
            "id",
            "kind",
            "title",
            "description",
            "category",
            "typical_contents",
            "photo_display",
            # LP-54: NORMAL, BLURRED or MAGIC (MAGIC: one tap to peek).
            "photo_effect",
            "ingredients_display",
            "allergens_display",
            "original_price",
            "discounted_price",
            "free_quantity",
            # LP-84: most units one customer may reserve (null = no limit).
            "max_per_customer",
            "pickup_address",
            "pickup_start",
            "pickup_end",
            "shop",
            "branch",
            # LP-94
            "delivery",
        ]
        read_only_fields = fields


LASTBAG = "LASTBAG"
ITEM = "ITEM"


class RestaurantOfferSerializer(PublicListingSerializer):
    """LP-39: an offer on its restaurant's page. LP-38 adds Listing.kind and the
    LastBag's typical contents; offers without a kind are specific items."""

    kind = serializers.SerializerMethodField()
    typical_contents = serializers.SerializerMethodField()

    def get_kind(self, obj):
        return getattr(obj, "kind", "") or ITEM

    def get_typical_contents(self, obj):
        return getattr(obj, "typical_contents", "") or ""

    class Meta(PublicListingSerializer.Meta):
        fields = [*PublicListingSerializer.Meta.fields, "kind", "typical_contents"]
        read_only_fields = fields


class PublicListingDetailSerializer(PublicListingSerializer):
    """One offer, plus the terms revision a reservation must quote."""

    class Meta(PublicListingSerializer.Meta):
        fields = [*PublicListingSerializer.Meta.fields, "terms_revision"]
        read_only_fields = fields


# LP-12: Stock adjustment request and history
class StockAdjustmentRequestSerializer(
    RejectUnknownFieldsMixin,
    serializers.Serializer,
):
    """
    Only the change and its reason can be supplied.
    Listing, actor and kind come from the server.
    """

    quantity_change = serializers.IntegerField()
    reason = serializers.CharField(max_length=500)


class StockAdjustmentSerializer(serializers.ModelSerializer):

    class Meta:
        model = StockAdjustment

        fields = [
            "id",
            "listing",
            "quantity_change",
            "reason",
            "kind",
            "reservation_ref",
            "actor_user_id",
            "created_at",
        ]

        read_only_fields = fields


# LP-45: a rejected owner asks for review again, with an optional note.
class ReviewAgainSerializer(RejectUnknownFieldsMixin, serializers.Serializer):
    # Only a note: the status is never chosen by the owner.
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True, default="")
