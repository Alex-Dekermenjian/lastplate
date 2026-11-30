"""LP-81: giving a rating after pickup, and the admin's Ratings console.

Reservations decides everything (your own order, Paid, once, within 7 days)
and checks the token again; these views only post the form and say what
happened. Restaurants and the admin are turned away before any call is made.
"""

from django import forms
from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from . import services
from .account_views import admin_required, authenticated_call, customer_required
from .browse_views import lebanon_time
from .ratings import MAX_COMMENT_LENGTH, stars_text
from .services import ServiceUnavailable

THANKS = "Thank you for rating your order!"
RATE_UNSURE = ("We couldn't confirm your rating. Open the order again: if it doesn't show your rating, "
               "please send it again.")
RATE_FAILED = "Your rating couldn't be saved. Please try again."
UNSURE = "We couldn't reach the service, so we can't tell whether this was saved. Check the page before trying again."


class RatingForm(forms.Form):
    stars = forms.TypedChoiceField(
        choices=[(str(n), str(n)) for n in range(1, 6)], coerce=int,
        error_messages={"required": "Choose 1 to 5 stars.", "invalid_choice": "Choose 1 to 5 stars."})
    comment = forms.CharField(
        required=False, max_length=MAX_COMMENT_LENGTH,
        error_messages={"max_length": f"Keep your comment under {MAX_COMMENT_LENGTH} characters."})

    def clean_comment(self):
        return (self.cleaned_data.get("comment") or "").strip()


@customer_required
@require_POST
def order_rate(request, reservation_ref):
    """The customer rates one of their Paid orders (1 to 5 stars, optional comment)."""
    form = RatingForm(request.POST)
    if not form.is_valid():
        first = next(iter(form.errors.values()))[0]
        messages.error(request, first)
        return redirect("order-detail", reservation_ref=reservation_ref)
    try:
        status, data = authenticated_call(request, services.rate_order, reservation_ref,
                                          form.cleaned_data["stars"], form.cleaned_data["comment"])
    except ServiceUnavailable:
        messages.error(request, RATE_UNSURE)
        return redirect("order-detail", reservation_ref=reservation_ref)
    if status == 201:
        messages.success(request, THANKS)
    elif status in (400, 404, 409) and isinstance(data, dict) and data.get("detail"):
        messages.error(request, data["detail"])
    else:
        messages.error(request, RATE_FAILED)
    return redirect("order-detail", reservation_ref=reservation_ref)


# ---------------------------------------------------------------------------
# The admin's Ratings page: every comment, with Hide / Show again.
# ---------------------------------------------------------------------------

def _for_admin(item):
    moment = lebanon_time(item.get("created_at"))
    return {
        "ref": item.get("ref") or "",
        "stars": item.get("stars"),
        "stars_text": stars_text(item.get("stars")),
        "comment": item.get("comment") or "",
        "first_name": item.get("first_name") or "Customer",
        "customer_user_id": item.get("customer_user_id"),
        "shop_id": item.get("shop_id"),
        "shop_name": item.get("shop_name") or "",
        "hidden": item.get("hidden") is True,
        "date": f"{moment.day} {moment:%b %Y}, {moment:%H:%M}" if moment else "",
    }


@admin_required
def console_ratings(request):
    try:
        status, data = authenticated_call(request, services.admin_ratings)
    except ServiceUnavailable:
        status, data = None, None
    ok = status == 200 and isinstance(data, dict) and isinstance(data.get("ratings"), list)
    return render(request, "frontend/console_ratings.html", {
        "ratings": [_for_admin(item) for item in data["ratings"] if isinstance(item, dict)] if ok else [],
        "unavailable": not ok,
        "console_page": "ratings",
    })


def _hide_or_show(request, rating_ref, function, done):
    try:
        status, body = authenticated_call(request, function, rating_ref)
    except ServiceUnavailable:
        messages.error(request, UNSURE)
        return redirect("console-ratings")
    if status == 200:
        messages.success(request, done)
    elif status == 404:
        raise Http404("Rating not found.")
    else:
        messages.error(request, (body or {}).get("detail") if isinstance(body, dict) and body.get("detail")
                       else "That didn't work. Please try again.")
    return redirect("console-ratings")


@admin_required
@require_POST
def console_hide_rating(request, rating_ref):
    return _hide_or_show(request, rating_ref, services.admin_hide_rating,
                         "The comment is hidden. The stars still count.")


@admin_required
@require_POST
def console_show_rating(request, rating_ref):
    return _hide_or_show(request, rating_ref, services.admin_unhide_rating, "The comment is shown again.")
