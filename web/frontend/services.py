"""Calls to the Accounts, Marketplace and Reservations APIs.

The frontend never touches another service's database. Each call returns
(status, data). A timeout, connection failure or 5xx response raises
ServiceUnavailable: the caller cannot tell whether the request took effect.
Passwords and tokens are never logged or put in exception messages.
"""

import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

from django.conf import settings
from django.views.decorators.debug import sensitive_variables

from config import request_log

from . import resilience


def _add_request_id(headers):
    """LP-91: the same X-Request-ID on every call made for one page request."""
    request_id = request_log.current_request_id()
    if request_id:
        headers[request_log.HEADER] = request_id


class ServiceUnavailable(Exception):
    """No usable answer from a service; the outcome of the request is unknown."""


def _read_json(response):
    try:
        return json.load(response)
    except ValueError:
        return {}


@sensitive_variables("payload", "token", "body", "headers")
def _call(service, method, path, payload=None, token=None, timeout=None, csv=False):
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {"Accept": "text/csv" if csv else "application/json"}
    _add_request_id(headers)

    if body is not None:
        headers["Content-Type"] = "application/json"

    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = Request(
        settings.SERVICE_URLS[service] + path,
        data=body,
        method=method,
        headers=headers,
    )

    def attempt():
        try:
            with urlopen(
                request,
                timeout=timeout or settings.SERVICE_API_TIMEOUT_SECONDS,
            ) as response:
                if csv:
                    if response.headers.get_content_type() != "text/csv":
                        raise ServiceUnavailable(service)
                    return response.status, response.read()
                return response.status, _read_json(response)
        except HTTPError as error:
            return _http_error(service, error)
        except (URLError, TimeoutError, OSError) as error:
            _network_error(service, error)

    # LP-89: through this service's circuit breaker; only reads are retried.
    return resilience.call(service, attempt, safe_to_retry=method in SAFE_METHODS, unavailable=ServiceUnavailable)


# LP-89: methods that are safe to repeat. Every other call (sign-in,
# checkout, cancel, edits) is sent once, whatever happens.
SAFE_METHODS = ("GET", "HEAD")
_TEMPORARY_STATUSES = (502, 503, 504)


def _http_error(service, error):
    """4xx: the service answered. 502/503/504: temporary (retryable for reads).
    Any other 5xx: unknown outcome."""
    if error.code in _TEMPORARY_STATUSES:
        raise resilience.TemporaryError(service) from None
    if error.code >= 500:
        raise ServiceUnavailable(service) from None
    return error.code, _read_json(error)


def _network_error(service, error):
    """Refused or reset at once: temporary. A timeout or anything else:
    unknown outcome, never retried."""
    reason = getattr(error, "reason", error)
    if isinstance(reason, (ConnectionRefusedError, ConnectionResetError)):
        raise resilience.TemporaryError(service) from None
    raise ServiceUnavailable(service) from None


def _encode_multipart(fields=None, files=None):
    fields = fields or {}
    files = files or {}

    boundary = f"----LastPlateBoundary{uuid4().hex}"
    chunks = []

    def add_text(value):
        chunks.append(value.encode("utf-8"))

    for name, value in fields.items():
        add_text(f"--{boundary}\r\n")
        add_text(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
        )
        add_text(str(value))
        add_text("\r\n")

    for field_name, uploaded_file in files.items():
        if hasattr(uploaded_file, "seek"):
            uploaded_file.seek(0)

        filename = os.path.basename(
            getattr(uploaded_file, "name", "upload.bin")
        )
        content_type = (
            getattr(uploaded_file, "content_type", None)
            or "application/octet-stream"
        )
        file_bytes = uploaded_file.read()

        add_text(f"--{boundary}\r\n")
        add_text(
            f'Content-Disposition: form-data; name="{field_name}"; '
            f'filename="{filename}"\r\n'
        )
        add_text(f"Content-Type: {content_type}\r\n\r\n")
        chunks.append(file_bytes)
        add_text("\r\n")

    add_text(f"--{boundary}--\r\n")

    return boundary, b"".join(chunks)


@sensitive_variables("fields", "files", "token", "body", "headers")
def _call_multipart(
    service,
    method,
    path,
    fields=None,
    files=None,
    token=None,
):
    boundary, body = _encode_multipart(
        fields=fields,
        files=files,
    )

    headers = {
        "Accept": "application/json",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }

    if token:
        headers["Authorization"] = f"Bearer {token}"
    _add_request_id(headers)

    request = Request(
        settings.SERVICE_URLS[service] + path,
        data=body,
        method=method,
        headers=headers,
    )

    def attempt():
        try:
            with urlopen(
                request,
                timeout=settings.SERVICE_API_TIMEOUT_SECONDS,
            ) as response:
                return response.status, _read_json(response)
        except HTTPError as error:
            return _http_error(service, error)
        except (URLError, TimeoutError, OSError) as error:
            _network_error(service, error)

    # LP-89: uploads go through the breaker but are never retried.
    return resilience.call(service, attempt, safe_to_retry=False, unavailable=ServiceUnavailable)


REGISTER_PATHS = {
    "restaurant": "/api/auth/register/",
    "customer": "/api/auth/register/customer/",
}


@sensitive_variables("password")
def register(display_name, email, password, account_type="restaurant"):
    """Create an account. Only the two public account types exist; the role is
    chosen by which Accounts endpoint is called, never sent as a field."""
    return _call(
        "accounts",
        "POST",
        REGISTER_PATHS[account_type],
        {
            "display_name": display_name,
            "email": email,
            "password": password,
        },
    )


@sensitive_variables("password", "payload")
def sign_in(email, password, remember_me=False):
    payload = {"email": email, "password": password}
    if remember_me:
        # LP-50: "Keep me logged in" asks Accounts for a 30-day refresh token.
        payload["remember_me"] = True
    return _call("accounts", "POST", "/api/auth/token/", payload)


@sensitive_variables("access")
def account(access):
    return _call(
        "accounts",
        "GET",
        "/api/users/me/",
        token=access,
    )


@sensitive_variables("refresh_token")
def refresh(refresh_token):
    return _call(
        "accounts",
        "POST",
        "/api/auth/token/refresh/",
        {"refresh": refresh_token},
    )


@sensitive_variables("access")
def update_account(access, display_name):
    """LP-18: change the signed-in user's own display name."""
    return _call(
        "accounts",
        "PATCH",
        "/api/users/me/",
        {"display_name": display_name},
        token=access,
    )


@sensitive_variables("refresh_token")
def sign_out(refresh_token):
    return _call(
        "accounts",
        "POST",
        "/api/auth/logout/",
        {"refresh": refresh_token},
    )


@sensitive_variables("access")
def create_shop(access, name):
    return _call(
        "marketplace",
        "POST",
        "/api/shops/",
        {"name": name},
        token=access,
    )


@sensitive_variables("access")
def my_shop(access):
    return _call(
        "marketplace",
        "GET",
        "/api/shops/me/",
        token=access,
    )


@sensitive_variables("access")
def update_shop(access, profile, images=None):
    """LP-8 profile edit. LP-59: a new logo or cover photo goes as multipart."""
    if images:
        return _call_multipart(
            "marketplace",
            "PATCH",
            "/api/shops/me/",
            fields=profile,
            files=images,
            token=access,
        )
    return _call(
        "marketplace",
        "PATCH",
        "/api/shops/me/",
        profile,
        token=access,
    )


# LP-37: Send the restaurant's request to join LastPlate (with its images).
@sensitive_variables("access", "files")
def submit_application(access, fields, files):
    return _call_multipart(
        "marketplace",
        "POST",
        "/api/shops/me/application/",
        fields=fields,
        files=files,
        token=access,
    )


# LP-10 and LP-11: Retrieve the authenticated shop's food listings.
@sensitive_variables("access")
def my_listings(access):
    return _call(
        "marketplace",
        "GET",
        "/api/listings/mine",
        token=access,
    )


# LP-10: Create a new food listing as a draft.
@sensitive_variables("access")
def create_listing(access, listing_data):
    return _call(
        "marketplace",
        "POST",
        "/api/listings",
        listing_data,
        token=access,
    )


# LP-11: Upload or replace a draft listing photo.
@sensitive_variables("access", "uploaded_file")
def upload_listing_photo(access, listing_id, uploaded_file):
    return _call_multipart(
        "marketplace",
        "POST",
        f"/api/listings/{listing_id}/photo",
        files={"photo": uploaded_file},
        token=access,
    )

# LP-10: Edit an existing draft listing.
@sensitive_variables("access")
def edit_listing(access, listing_id, listing_data):
    return _call(
        "marketplace",
        "PATCH",
        f"/api/listings/{listing_id}",
        listing_data,
        token=access,
    )

# LP-9 and LP-10: Publish an approved shop's draft listing.
@sensitive_variables("access")
def publish_listing(access, listing_id):
    return _call(
        "marketplace",
        "POST",
        f"/api/listings/{listing_id}/publish",
        {},
        token=access,
    )


# LP-45: a rejected restaurant asks for review again (Pending, never Approved).
@sensitive_variables("access")
def review_again(access, note):
    return _call("marketplace", "POST", "/api/shops/me/review-again", {"note": note}, token=access)


# LP-58: quick actions from the owner's offer list.
@sensitive_variables("access")
def mark_sold_out(access, listing_id):
    return _call("marketplace", "POST", f"/api/listings/{int(listing_id)}/sold-out", token=access)


@sensitive_variables("access")
def unpublish_listing(access, listing_id):
    """LP-29: take a published offer down; reservations already made stay."""
    return _call("marketplace", "POST", f"/api/listings/{int(listing_id)}/unpublish", token=access)


@sensitive_variables("access")
def delete_draft(access, listing_id):
    return _call("marketplace", "POST", f"/api/listings/{int(listing_id)}/delete", token=access)


@sensitive_variables("access")
def repost_listing(access, listing_id):
    """LP-44: a new draft from an ended offer, with today's pickup hours."""
    return _call("marketplace", "POST", f"/api/listings/{int(listing_id)}/repost", token=access)


# LP-12: Change a published listing's stock with a reason.
@sensitive_variables("access")
def adjust_stock(access, listing_id, quantity_change, reason):
    return _call(
        "marketplace",
        "POST",
        f"/api/listings/{listing_id}/stock-adjustments",
        {
            "quantity_change": quantity_change,
            "reason": reason,
        },
        token=access,
    )


# LP-12: A listing's stock adjustment history, newest first.
@sensitive_variables("access")
def stock_history(access, listing_id):
    return _call(
        "marketplace",
        "GET",
        f"/api/listings/{listing_id}/stock-adjustments",
        token=access,
    )


# LP-57: Admin API for /console. Marketplace accepts only Admin tokens here.
@sensitive_variables("access")
def admin_summary(access):
    return _call("marketplace", "GET", "/api/admin/summary", token=access)


@sensitive_variables("access")
def admin_shops(access, approval_status):
    return _call("marketplace", "GET", f"/api/admin/shops?{urlencode({'status': approval_status})}", token=access)


@sensitive_variables("access")
def admin_shop(access, shop_id):
    return _call("marketplace", "GET", f"/api/admin/shops/{int(shop_id)}", token=access)


@sensitive_variables("access")
def admin_review_shop(access, shop_id, decision):
    return _call("marketplace", "POST", f"/api/admin/shops/{int(shop_id)}/review", decision, token=access)


# LP-80: customers' expired-order strikes (Reservations, Admin token only).
@sensitive_variables("access")
def admin_customers(access):
    return _call("reservations", "GET", "/api/admin/customers", token=access)


@sensitive_variables("access")
def admin_customer(access, customer_user_id):
    return _call("reservations", "GET", f"/api/admin/customers/{int(customer_user_id)}", token=access)


@sensitive_variables("access")
def admin_remove_strike(access, reservation_ref, reason):
    return _call("reservations", "POST", f"/api/admin/strikes/{reservation_ref}/remove",
                 {"reason": reason}, token=access)


# LP-60: the admin suspends/restores a restaurant, removes an offer, and
# blocks/unblocks a customer. Marketplace and Reservations check the Admin token.
@sensitive_variables("access")
def admin_suspend_shop(access, shop_id, reason):
    return _call("marketplace", "POST", f"/api/admin/shops/{int(shop_id)}/suspend", {"reason": reason}, token=access)


@sensitive_variables("access")
def admin_restore_shop(access, shop_id):
    return _call("marketplace", "POST", f"/api/admin/shops/{int(shop_id)}/restore", {}, token=access)


@sensitive_variables("access")
def admin_shop_listings(access, shop_id):
    return _call("marketplace", "GET", f"/api/admin/shops/{int(shop_id)}/listings", token=access)


@sensitive_variables("access")
def admin_remove_listing(access, listing_id, reason):
    return _call("marketplace", "POST", f"/api/admin/listings/{int(listing_id)}/remove", {"reason": reason},
                 token=access)


@sensitive_variables("access")
def admin_block_customer(access, customer_user_id, until, reason):
    return _call("reservations", "POST", f"/api/admin/customers/{int(customer_user_id)}/block",
                 {"until": until, "reason": reason}, token=access)


@sensitive_variables("access")
def admin_unblock_customer(access, customer_user_id):
    return _call("reservations", "POST", f"/api/admin/customers/{int(customer_user_id)}/unblock", {}, token=access)


# LP-25: before the offers list is shown, Reservations expires late orders so
# their food is back on sale even if its background timer is asleep. Never
# makes a page fail or wait long: any problem is ignored (the timer retries).
EXPIRE_TIMEOUT_SECONDS = 2


def expire_late_orders():
    try:
        _call("reservations", "POST", "/api/timers/expire", {}, timeout=EXPIRE_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 - best effort only
        pass


# Demo clock only: the clock moved back, so orders placed after the new time
# are deleted and their food goes back on sale. Marketplace is called too.
REWIND_TIMEOUT_SECONDS = 15


def rewind_orders(since):
    return _call("reservations", "POST", "/api/demo/rewind", {"since": since.isoformat()},
                 timeout=REWIND_TIMEOUT_SECONDS)


# LP-13: Public marketplace. No token is sent: these pages need no sign-in.
def browse_listings():
    expire_late_orders()
    return _call(
        "marketplace",
        "GET",
        "/api/listings",
    )


def listing_offer(listing_id):
    expire_late_orders()
    return _call(
        "marketplace",
        "GET",
        f"/api/listings/{int(listing_id)}",
    )


# LP-39: A restaurant's public page. No token: anyone may open it.
def restaurant_page(shop_id):
    expire_late_orders()
    return _call(
        "marketplace",
        "GET",
        f"/api/shops/{int(shop_id)}",
    )


# LP-54: the magic peek. One tap per customer per offer, saved by Marketplace.
@sensitive_variables("access")
def peek_photo(access, listing_id, x, y):
    return _call(
        "marketplace",
        "POST",
        f"/api/listings/{int(listing_id)}/peek",
        {"x": x, "y": y},
        token=access,
    )


# LP-54: this customer's saved peeks for the offers on one page.
@sensitive_variables("access")
def my_peeks(access, listing_ids):
    query = urlencode({"listings": ",".join(str(int(pk)) for pk in listing_ids)})
    return _call("marketplace", "GET", f"/api/peeks/mine?{query}", token=access)


OWNER_PHOTO_TYPES = {"image/jpeg", "image/png"}
MAX_OWNER_PHOTO_BYTES = 10 * 1024 * 1024


# LP-54: the owner's real photo, whatever effect customers get. Returns
# (status, (content_type, bytes)) on success, (status, None) otherwise.
@sensitive_variables("access", "headers")
def owner_listing_photo(access, listing_id):
    headers = {"Accept": "image/jpeg, image/png", "Authorization": f"Bearer {access}"}
    request = Request(
        settings.SERVICE_URLS["marketplace"] + f"/api/listings/{int(listing_id)}/photo/original",
        method="GET",
        headers=headers,
    )
    try:
        with urlopen(request, timeout=settings.SERVICE_API_TIMEOUT_SECONDS) as response:
            content_type = response.headers.get_content_type()
            body = response.read(MAX_OWNER_PHOTO_BYTES + 1)
    except HTTPError as error:
        if error.code >= 500:
            raise ServiceUnavailable("marketplace") from None
        return error.code, None
    except (URLError, TimeoutError, OSError):
        raise ServiceUnavailable("marketplace") from None
    if content_type not in OWNER_PHOTO_TYPES or len(body) > MAX_OWNER_PHOTO_BYTES:
        raise ServiceUnavailable("marketplace")
    return 200, (content_type, body)


# LP-68: the owner's branches. Marketplace finds the restaurant from the token.
@sensitive_variables("access")
def my_branches(access):
    return _call("marketplace", "GET", "/api/shops/me/branches/", token=access)


@sensitive_variables("access")
def add_branch(access, branch):
    return _call("marketplace", "POST", "/api/shops/me/branches/", branch, token=access)


@sensitive_variables("access")
def update_branch(access, branch_id, changes):
    return _call("marketplace", "PATCH", f"/api/shops/me/branches/{int(branch_id)}/", changes, token=access)


@sensitive_variables("access")
def remove_branch(access, branch_id):
    return _call("marketplace", "DELETE", f"/api/shops/me/branches/{int(branch_id)}/", token=access)


# LP-19: checkout. The answer can take several Marketplace calls (one per
# item), so it gets a longer timeout than other calls.
@sensitive_variables("access", "delivery")
def create_reservation(access, request_key, lines, customer_phone="", delivery=None, payment_method=None):
    """LP-94: with `delivery` ({address, area, phone, notes}) the order is
    delivered; without it the request is exactly the pickup one as before.
    LP-96: payment_method "ONLINE" makes it a Pay online order; without it,
    cash, exactly as before."""
    body = {"request_key": request_key, "lines": lines, **({"customer_phone": customer_phone} if customer_phone else {})}
    if delivery is not None:
        body.update(fulfilment="DELIVERY", delivery=delivery)
    if payment_method == "ONLINE":
        body["payment_method"] = "ONLINE"
    return _call("reservations", "POST", "/api/reservations", body,
                 token=access, timeout=settings.CHECKOUT_TIMEOUT_SECONDS)


# LP-78: the customer's own orders (Reservations answers only for this token's customer).
@sensitive_variables("access")
def my_orders(access):
    return _call("reservations", "GET", "/api/reservations", token=access)


# LP-52: the customer's "Your impact" (own Paid orders) and everyone's month.
@sensitive_variables("access")
def my_impact(access):
    return _call("reservations", "GET", "/api/reservations/impact", token=access)


# LP-41: the customer's in-app notifications.
@sensitive_variables("access")
def notifications(access, count_only=False):
    return _call("reservations", "GET", "/api/notifications" + ("?count_only=1" if count_only else ""), token=access)


@sensitive_variables("access")
def mark_notifications_read(access, refs=None):
    """Mark the given notifications read, or all of them when refs is None."""
    return _call("reservations", "POST", "/api/notifications/read",
                 {} if refs is None else {"refs": list(refs)}, token=access)


@sensitive_variables("access")
def shop_orders(access, filters=None):
    return _call("reservations", "GET", "/api/shop/reservations?" + urlencode(filters or {}), token=access)


@sensitive_variables("access")
def shop_sales(access, filters=None):
    return _call("reservations", "GET", "/api/shop/sales?" + urlencode(filters or {}), token=access)


@sensitive_variables("access")
def export_sales(access, filters=None):
    return _call("reservations", "GET", "/api/shop/sales/export?" + urlencode(filters or {}), token=access, csv=True)


@sensitive_variables("access", "payload")
def pickup_lookup(access, payload):
    return _call("reservations", "POST", "/api/shop/reservations/lookup", payload, token=access)


@sensitive_variables("access", "payload")
def pickup_payment(access, ref, payload, undo=False):
    action = "undo" if undo else "collect"
    return _call("reservations", "POST", f"/api/shop/reservations/{ref}/{action}", payload, token=access)


@sensitive_variables("access")
def get_order(access, reservation_ref):
    return _call("reservations", "GET", f"/api/reservations/{reservation_ref}", token=access)


# LP-81: ratings after pickup. Reservations owns them. The summary and the
# reviews are public (no token); the pages that show them never wait long.
RATINGS_TIMEOUT_SECONDS = 3


@sensitive_variables("access")
def rate_order(access, reservation_ref, stars, comment):
    return _call("reservations", "POST", f"/api/reservations/{reservation_ref}/rating",
                 {"stars": int(stars), "comment": comment}, token=access)


def rating_summaries(shop_ids):
    ids = ",".join(str(int(shop_id)) for shop_id in shop_ids)
    return _call("reservations", "GET", f"/api/ratings/summary?shop_ids={ids}", timeout=RATINGS_TIMEOUT_SECONDS)


def shop_reviews(shop_id):
    return _call("reservations", "GET", f"/api/ratings/reviews?shop_id={int(shop_id)}",
                 timeout=RATINGS_TIMEOUT_SECONDS)


@sensitive_variables("access")
def admin_ratings(access):
    return _call("reservations", "GET", "/api/admin/ratings", token=access)


@sensitive_variables("access")
def admin_hide_rating(access, rating_ref):
    return _call("reservations", "POST", f"/api/admin/ratings/{rating_ref}/hide", {}, token=access)


@sensitive_variables("access")
def admin_unhide_rating(access, rating_ref):
    return _call("reservations", "POST", f"/api/admin/ratings/{rating_ref}/unhide", {}, token=access)


# LP-27: the customer cancels their own order; Reservations decides and
# returns the food to Marketplace.
@sensitive_variables("access")
def cancel_order(access, reservation_ref):
    return _call("reservations", "POST", f"/api/reservations/{reservation_ref}/cancel", {}, token=access)


# LP-79: the restaurant cancels one order, or all of a branch's for today,
# with a reason. Reservations checks the shop owns them and tells Marketplace.
@sensitive_variables("access")
def shop_cancel_order(access, reservation_ref, reason):
    return _call("reservations", "POST", f"/api/shop/reservations/{reservation_ref}/cancel",
                 {"reason": reason}, token=access)


@sensitive_variables("access")
def shop_cancel_all(access, branch_id, reason):
    return _call("reservations", "POST", "/api/shop/reservations/cancel-all",
                 {"branch_id": branch_id, "reason": reason}, token=access)


# LP-96: pay a Pay online order. Synchronous: Reservations answers once the
# Payment service has. The card goes only in this request body.
@sensitive_variables("access", "card")
def pay_order(access, reservation_ref, card):
    return _call("reservations", "POST", f"/api/reservations/{reservation_ref}/pay", {"card": card},
                 token=access, timeout=settings.CHECKOUT_TIMEOUT_SECONDS)


# LP-95: the customer's delivery tracking (Delivery answers only for this
# token's customer), and the restaurant's next delivery step (Reservations).
@sensitive_variables("access")
def delivery_tracking(access, reservation_ref):
    return _call("delivery", "GET", f"/api/deliveries/{reservation_ref}", token=access)


@sensitive_variables("access", "payload")
def shop_delivery_step(access, reservation_ref, payload):
    return _call("reservations", "POST", f"/api/shop/reservations/{reservation_ref}/delivery-step", payload,
                 token=access)


# LP-82: a customer's favourite restaurants. Marketplace finds the customer
# from the token, so these never name a customer.
@sensitive_variables("access")
def toggle_favourite(access, shop_id):
    return _call("marketplace", "POST", f"/api/favourites/shops/{int(shop_id)}/toggle", token=access)


@sensitive_variables("access")
def favourite_shops(access):
    return _call("marketplace", "GET", "/api/favourites/shops", token=access)


@sensitive_variables("access")
def favourite_offers(access):
    expire_late_orders()
    return _call("marketplace", "GET", "/api/favourites/offers", token=access)


# LP-50: choosing a new password, and the admin's temporary passwords.
@sensitive_variables("access", "current_password", "new_password")
def change_password(access, current_password, new_password):
    return _call("accounts", "POST", "/api/users/me/password/",
                 {"current_password": current_password, "new_password": new_password}, token=access)


@sensitive_variables("access")
def admin_find_accounts(access, query):
    return _call("accounts", "GET", f"/api/admin/users/?{urlencode({'q': query})}", token=access)


@sensitive_variables("access")
def admin_set_temporary_password(access, user_id):
    return _call("accounts", "POST", f"/api/admin/users/{int(user_id)}/temporary-password/", token=access)
