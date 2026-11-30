"""Login, sign-up, sign-out and the shop workspace (LP-7, LP-56).

One login page serves every account; the account's role decides where it lands
and which pages it may open.
"""

from functools import wraps
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_POST

from . import services, tokens
from .browse_views import lebanon_time, pickup_window
from .listing_photos import photo_url
from .forms import PROFILE_IMAGES, LoginForm, ProfileForm, ShopProfileForm, SignUpForm
from .services import ServiceUnavailable

ACCOUNT_KEY = "account"
# LP-50: set while the account must replace a temporary password.
NEW_PASSWORD_KEY = "must_change_password"
PENDING_SHOP_KEY = "pending_shop_name"

CUSTOMER = "CUSTOMER"
SHOP_OPERATOR = "SHOP_OPERATOR"
ADMIN = "ADMIN"

INVALID_LOGIN = "Email or password is incorrect."
TOO_MANY_SIGN_INS = "Too many sign-in attempts. Please wait a minute and try again."
TOO_MANY_REGISTRATIONS = "Too many registration attempts from this connection. Please try again later."
SIGN_IN_UNAVAILABLE = "Sign-in is temporarily unavailable. Please try again in a few minutes."
REGISTRATION_UNCONFIRMED = (
    "We couldn't reach the account service, so we can't tell whether your account was created. "
    "Wait a few minutes, then try logging in with these details. If that fails, sign up again."
)
REGISTRATION_FAILED = "We couldn't complete your sign-up. Please check your details and try again."
SHOPS_ONLY = "That page is for restaurant accounts."
CUSTOMERS_ONLY = "That page is for customer accounts."
ADMINS_ONLY = "That page is for the LastPlate administrator."
SESSION_ENDED = "Your session has ended. Please log in again."

STATUS_EXPLANATIONS = {
    "PENDING": ("Pending review", "A LastPlate administrator checks new shops before they can publish offers. You can prepare drafts now, but you can't publish yet."),
    "APPROVED": ("Approved", "Your shop is approved. You can publish food offers below."),
    "REJECTED": ("Not approved", "Your shop was not approved, so it can't publish offers and any published offers are hidden from customers. Please contact the LastPlate team."),
}


LISTING_STATUS_LABELS = {
    "DRAFT": "Draft",
    "PUBLISHED": "Published",
    "WITHDRAWN": "Taken down",
}


def listing_summary(listing, shop):
    """What the workspace says about an offer, including whether customers see it."""
    start = lebanon_time(listing.get("pickup_start"))
    end = lebanon_time(listing.get("pickup_end"))
    published = listing.get("status") == "PUBLISHED"
    pickup_ended = end is not None and end <= timezone.now()
    free = listing.get("free_quantity")

    hidden_because = ""
    if listing.get("status") == "WITHDRAWN":
        hidden_because = "you took it down. Orders already reserved can still be picked up."
    elif published:
        if shop.get("approval_status") != "APPROVED":
            hidden_because = "your shop isn't approved."
        elif pickup_ended:
            hidden_because = "its pickup time has ended."
        elif start is not None and start > timezone.now():
            hidden_because = f"its pickup hasn't started. It will appear for customers at {start.strftime('%a %d %b, %H:%M')}."
        elif free is not None and free <= 0:
            hidden_because = "it has sold out. Add stock to show it again."

    if published and not hidden_because and shop.get("suspended_at"):
        hidden_because = "LastPlate suspended your restaurant."  # LP-60

    # LP-68: which branch the offer is at, when the restaurant has several.
    branch = listing.get("branch_details") if isinstance(listing.get("branch_details"), dict) else {}
    several_branches = len(shop.get("branches") or []) > 1

    return {
        "branch_name": branch.get("name", "") if several_branches else "",
        "status_label": LISTING_STATUS_LABELS.get(listing.get("status"), listing.get("status")),
        "pickup_window": pickup_window(start, end) if start and end else "",
        "pickup_ended": pickup_ended,
        "hidden_because": hidden_because,
        "visible_to_customers": published and not hidden_because,
        # LP-58: which tab of the offer list it belongs to.
        "tab": offer_tab(listing.get("status"), pickup_ended),
        "can_mark_sold_out": published and not pickup_ended and (free is None or free > 0),
        # LP-29: take it down; orders already reserved stay valid.
        "can_unpublish": published and not pickup_ended,
        **offer_counts(listing),
    }


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def offer_counts(listing):
    """LP-29: "3 posted · 1 reserved · 2 left · 0 sold" for an offer that was
    published. reserved = held for orders not picked up yet, sold = picked up,
    left = free. Stock can't go below already_reserved (reserved + sold)."""
    if listing.get("status") == "DRAFT":
        return {"counts_line": "", "already_reserved": 0, "lowest_change": None}
    posted = _count(listing.get("total_quantity"))
    reserved = _count(listing.get("reserved_quantity"))
    sold = _count(listing.get("sold_quantity"))
    free = listing.get("free_quantity")
    left = _count(free) if free is not None else max(posted - reserved - sold, 0)
    committed = listing.get("committed_quantity")
    already = _count(committed) if committed is not None else reserved + sold
    return {
        "counts_line": f"{posted} posted · {reserved} reserved · {left} left · {sold} sold",
        "posted_count": posted,
        "reserved_count": reserved,
        "left_count": left,
        "sold_count": sold,
        "already_reserved": already,
        # The most the owner can remove: what is left, never what is reserved.
        "lowest_change": -left,
    }


# LP-58: the owner's offers in three tabs.
OFFER_TABS = [
    ("live", "Live"),
    ("drafts", "Drafts"),
    ("ended", "Ended"),
]


def offer_tab(status, pickup_ended):
    if status == "DRAFT":
        return "drafts"
    if status == "PUBLISHED" and not pickup_ended:
        return "live"
    return "ended"


def offer_tabs(listings, wanted):
    """The tabs with their counts, and which one is open: the one asked
    for, else Live when there is something live, else Drafts."""
    counts = {key: 0 for key, _ in OFFER_TABS}
    for listing in listings:
        counts[listing["tab"]] += 1
    if wanted not in counts:
        wanted = "live" if counts["live"] or not counts["drafts"] else "drafts"
    return [
        {"key": key, "label": label, "count": counts[key], "active": key == wanted}
        for key, label in OFFER_TABS
    ], wanted


def unapproved_shop_page(shop):
    """LP-37: where an owner goes instead of the workspace while their
    restaurant isn't approved: the request form, or their request's status."""
    status = shop.get("approval_status")
    if status == "APPROVED":
        return None
    if status == "REJECTED" or shop.get("application_sent"):
        return "request-status"
    return "restaurant-apply"


class SessionEnded(Exception):
    """The refresh token was rejected; the person must log in again."""


def signed_in(request):
    return bool(tokens.get_refresh_token(request) and request.session.get(ACCOUNT_KEY))


def landing_url(account):
    """Where an account goes after login, or when it opens a page that isn't for it."""
    if account.get("role") == ADMIN:
        return reverse("console")
    if account.get("is_staff"):
        return settings.STAFF_ADMIN_URL  # TODO: /console later
    if account.get("role") == SHOP_OPERATOR:
        return reverse("workspace")  # TODO: /business later
    return reverse("home")


def return_path(request):
    """Where a customer lands after logging in again.

    A page opened with GET comes back to itself. A button (POST) cannot be
    repeated by the browser after logging in, and some buttons are POST-only
    (Reserve, for example), so it comes back to the page the button was on,
    when the browser says which page that was and it is this site.
    """
    if request.method != "GET":
        referer = request.META.get("HTTP_REFERER", "")
        if referer and url_has_allowed_host_and_scheme(
            referer, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            parts = urlsplit(referer)
            if parts.path.startswith("/"):
                return parts.path + (f"?{parts.query}" if parts.query else "")
    return request.get_full_path()


def login_with_next(request):
    """Send the person to /login and bring them back to where they were."""
    return redirect(f"{reverse('login')}?{urlencode({'next': return_path(request)})}")


def session_ended(request, account):
    """End the web session and ask the person to log in again.

    LP-18: a customer returns to the page they were on once logged back in.
    The view never ran, so nothing is changed: no cart change, no name change,
    no reservation and no stock movement.
    """
    tokens.clear_tokens(request)
    messages.info(request, SESSION_ENDED)
    if account.get("role") == CUSTOMER:
        return login_with_next(request)
    return redirect("login")


def role_required(role, refusal):
    """Allow signed-in accounts with this role only; never cache; end stale
    sessions cleanly. Anyone else is sent to their own landing page."""

    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if not signed_in(request):
                return redirect(f"{reverse('login')}?{urlencode({'next': request.get_full_path()})}")
            account = request.session[ACCOUNT_KEY]
            if account.get("role") != role:
                messages.info(request, refusal)
                return redirect(landing_url(account))
            if role == CUSTOMER and tokens.refresh_token_expired(request):
                # LP-18: the sign-in has run out even though the browser still
                # holds a session cookie (cart, checkout and profile all land here).
                return session_ended(request, account)
            try:
                return view(request, *args, **kwargs)
            except SessionEnded:
                return session_ended(request, account)

        return never_cache(wrapper)

    return decorator


operator_required = role_required(SHOP_OPERATOR, SHOPS_ONLY)
customer_required = role_required(CUSTOMER, CUSTOMERS_ONLY)
admin_required = role_required(ADMIN, ADMINS_ONLY)


def authenticated_call(request, call, *args):
    """Call a service with the session's access token, renewing it once if expired."""
    status, data = call(tokens.get_access_token(request), *args)
    if status != 401:
        return status, data
    refresh_status, refreshed = services.refresh(tokens.get_refresh_token(request))
    if refresh_status != 200 or "access" not in refreshed:
        raise SessionEnded
    tokens.set_access_token(request, refreshed["access"])
    return call(refreshed["access"], *args)


def start_session(request, token_data, account, remember=None):
    tokens.store_tokens(request, token_data["access"], token_data["refresh"])
    request.session[ACCOUNT_KEY] = {key: account[key] for key in ("id", "email", "display_name", "role")}
    if account.get("must_change_password"):
        request.session[NEW_PASSWORD_KEY] = True  # LP-50
    if remember is False:
        # Without "Keep me logged in" the session ends when the browser closes.
        request.session.set_expiry(0)
    elif remember:
        # LP-50: with it, 30 days, like the refresh token Accounts issued.
        request.session.set_expiry(settings.KEEP_LOGGED_IN_SESSION_AGE)
    # Sign-up (remember=None) keeps SESSION_COOKIE_AGE, the refresh-token lifetime.


@sensitive_variables("data")
def register_account(form, data):
    """Create the account. Returns (token_data, account) or None after adding form errors."""
    try:
        status, body = services.register(
            data["display_name"], data["email"], data["password"], data["account_type"]
        )
    except ServiceUnavailable:
        return recover_unconfirmed_registration(form, data)
    if status == 201:
        return body, body["user"]
    if status == 429:
        form.add_error(None, TOO_MANY_REGISTRATIONS)
    elif status == 400 and isinstance(body, dict):
        for field, errors in body.items():
            form.add_error(field if field in form.fields else None, errors)
    else:
        form.add_error(None, REGISTRATION_FAILED)
    return None


@sensitive_variables("data", "body")
def recover_unconfirmed_registration(form, data):
    """The outcome is unknown. Only a successful sign-in with the same email
    and password proves the account exists and belongs to this person."""
    try:
        status, body = services.sign_in(data["email"], data["password"])
        if status == 200:
            account_status, account = services.account(body["access"])
            if account_status == 200:
                return body, account
    except ServiceUnavailable:
        form.add_error(None, REGISTRATION_UNCONFIRMED)
        return None
    form.add_error(None, REGISTRATION_FAILED)
    return None


@sensitive_post_parameters("password")
@never_cache
def signup(request):
    if signed_in(request):
        return redirect(landing_url(request.session[ACCOUNT_KEY]))
    form = SignUpForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        result = register_account(form, form.cleaned_data)
        if result:
            token_data, account = result
            start_session(request, token_data, account)
            if account["role"] == SHOP_OPERATOR:
                messages.success(request, "Your account is ready. Now tell us about your restaurant.")
                return redirect("restaurant-apply")
            messages.success(request, f"Welcome to LastPlate, {account['display_name']}!")
            return redirect(landing_url(account))
    return render(request, "frontend/signup.html", {"form": form})


def safe_next(request):
    next_url = request.POST.get("next") or request.GET.get("next") or ""
    if url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return next_url
    return ""


@sensitive_post_parameters("password")
@never_cache
def login(request):
    next_url = safe_next(request)
    if signed_in(request):
        return redirect(next_url or landing_url(request.session[ACCOUNT_KEY]))

    form = LoginForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        remember = form.cleaned_data["remember_me"]
        try:
            status, token_data = services.sign_in(
                form.cleaned_data["email"], form.cleaned_data["password"], remember_me=remember
            )
            if status == 200:
                account_status, account = services.account(token_data["access"])
        except ServiceUnavailable:
            form.add_error(None, SIGN_IN_UNAVAILABLE)
        else:
            if status == 429:
                form.add_error(None, TOO_MANY_SIGN_INS)
            elif status != 200:
                form.add_error(None, INVALID_LOGIN)
            elif account_status != 200:
                form.add_error(None, SIGN_IN_UNAVAILABLE)
            elif account.get("is_staff") and account.get("role") != ADMIN:
                # Staff work in the Django admin, which has its own login, so
                # no web session is kept for them. The Admin role uses /console.
                revoke(token_data["refresh"])
                return redirect(landing_url(account))
            elif account.get("role") not in (CUSTOMER, SHOP_OPERATOR, ADMIN):
                revoke(token_data["refresh"])
                form.add_error(None, SIGN_IN_UNAVAILABLE)
            else:
                start_session(request, token_data, account, remember=remember)
                if account.get("must_change_password"):
                    return redirect("choose-new-password")  # LP-50
                return redirect(next_url or landing_url(account))
    return render(request, "frontend/login.html", {"form": form, "next": next_url})


def revoke(refresh_token):
    """Best effort: True if Accounts confirmed the refresh token can no longer be used."""
    try:
        status, _ = services.sign_out(refresh_token)
    except ServiceUnavailable:
        return False
    return status in (200, 401)  # 401: already invalid, expired or blacklisted


@require_POST
@never_cache
def sign_out(request):
    refresh_token = tokens.get_refresh_token(request)
    revoked = revoke(refresh_token) if refresh_token else True
    tokens.clear_tokens(request)  # always end the local session
    if revoked:
        messages.success(request, "You have signed out.")
    else:
        messages.warning(
            request,
            "You have signed out of this browser. We couldn't reach the account service to revoke "
            "your sign-in token; it was stored only on our server, has been deleted, and expires within 24 hours.",
        )
    return redirect("login")


NAME_NOT_SAVED = "We can't reach the account service right now, so your name was not saved. Please try again in a few minutes."


@customer_required
def my_account(request):
    """A customer's profile (LP-56, LP-18): name and email, change the name,
    log out. Only customers may open it."""
    account = request.session[ACCOUNT_KEY]
    form = ProfileForm(request.POST or None, initial={"display_name": account["display_name"]})
    if request.method == "POST" and form.is_valid():
        try:
            status, body = authenticated_call(request, services.update_account, form.cleaned_data["display_name"])
        except ServiceUnavailable:
            form.add_error(None, NAME_NOT_SAVED)
        else:
            if status == 200 and isinstance(body, dict) and body.get("display_name"):
                request.session[ACCOUNT_KEY] = {**account, "display_name": body["display_name"]}
                messages.success(request, "Your name has been saved.")
                return redirect("my-account")
            if status == 400 and isinstance(body, dict):
                for field, errors in body.items():
                    form.add_error(field if field in form.fields else None, errors)
            else:
                form.add_error(None, NAME_NOT_SAVED)
    return render(request, "frontend/my_account.html", {"account": account, "form": form})


@operator_required
def workspace(request):
    try:
        status, shop = authenticated_call(
            request,
            services.my_shop,
        )
    except ServiceUnavailable:
        status, shop = None, None

    if status == 404:
        return redirect("restaurant-apply")

    if status != 200:
        return render(
            request,
            "frontend/workspace.html",
            {"unavailable": True},
        )

    # LP-37: until approved, the owner sees their request instead.
    gate = unapproved_shop_page(shop)
    if gate:
        return redirect(gate)

    label, explanation = STATUS_EXPLANATIONS.get(
        shop["approval_status"],
        (shop["approval_status"], ""),
    )

    # LP-10 and LP-11: Load this operator's listings.
    try:
        listings_status, listings = authenticated_call(
            request,
            services.my_listings,
        )
    except ServiceUnavailable:
        listings_status, listings = None, None

    listings_unavailable = listings_status != 200

    if listings_unavailable:
        listings = []
    else:
    # Convert Marketplace media paths into browser-accessible URLs.
    # LP-54: always the real photo, with the effect customers get.
        from .photo_peek import owner_photo_fields  # photo_peek imports this module

        listings = [
            {
                **listing,
                **owner_photo_fields(listing),
                **listing_summary(listing, shop),
            }
            for listing in listings
        ]

    tabs, active_tab = offer_tabs(listings, request.GET.get("tab"))

    # LP-81: the restaurant sees the rating customers see on its public page.
    from . import ratings  # ratings imports browse_views, which imports this module

    shop_id = shop.get("id")
    return render(
        request,
        "frontend/workspace.html",
        {
            "rating": ratings.shop_summaries([shop_id]).get(shop_id) if shop_id else None,
            "reviews": ratings.shop_reviews(shop_id) if shop_id else [],
            "shop": shop,
            "status_label": label,
            "status_explanation": explanation,
            "listings": listings,
            "listings_unavailable": listings_unavailable,
            "offer_tabs": tabs,
            "active_tab": active_tab,
        },
    )



PROFILE_UNAVAILABLE = "We can't reach the shop service right now, so your changes were not saved. Please try again in a few minutes."


@operator_required
def shop_profile(request):
    """View and edit the operator's own shop profile (LP-8). Marketplace finds
    the shop from the access token, so no shop ID is ever sent from here."""
    try:
        status, shop = authenticated_call(request, services.my_shop)
    except ServiceUnavailable:
        status, shop = None, None
    if status == 404:
        return redirect("restaurant-apply")

    if request.method == "POST":
        form = ShopProfileForm(request.POST, request.FILES, current_area=(shop or {}).get("area"))
        if form.is_valid():
            details, images = form.details_and_images()
            try:
                save_status, body = authenticated_call(request, services.update_shop, details, images)
            except ServiceUnavailable:
                form.add_error(None, PROFILE_UNAVAILABLE)
            else:
                if save_status == 200:
                    messages.success(request, "Your shop profile has been saved.")
                    return redirect("workspace")
                if save_status == 400 and isinstance(body, dict):
                    for field, errors in body.items():
                        form.add_error(field if field in form.fields else None, errors)
                else:
                    form.add_error(None, PROFILE_UNAVAILABLE)
    elif status == 200:
        form = ShopProfileForm(
            initial={field: shop.get(field, "") for field in ShopProfileForm.base_fields if field not in PROFILE_IMAGES},
            current_area=shop.get("area"),
        )
    else:
        form = None  # cannot show current values without the shop service

    shop = shop if status == 200 else None
    status_label = STATUS_EXPLANATIONS.get(shop["approval_status"], (shop["approval_status"], ""))[0] if shop else ""
    return render(request, "frontend/shop_profile.html", {
        "form": form,
        "shop": shop,
        "status_label": status_label,
        # LP-59: what customers see now, above the fields that change it.
        "logo_url": photo_url((shop or {}).get("logo_display")),
        "cover_url": photo_url((shop or {}).get("photo_display")),
    })


@operator_required
def finish_setup(request):
    """LP-37: the LP-7 one-field setup is replaced by the three-step request."""
    return redirect("restaurant-apply")