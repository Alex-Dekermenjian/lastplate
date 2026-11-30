"""LP-68: the owner's Branches page: up to 3 branches, each like its own
store under the restaurant's name ("ZWZ · Hamra")."""

from django import forms
from django.contrib import messages
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods, require_POST

from . import services
from .account_views import authenticated_call, operator_required
from .apply_views import approved_shop_required
from .area_field import AreaField, area_choices
from .lebanon_places import grouped_choices
from .services import ServiceUnavailable

MAX_BRANCHES = 3
UNAVAILABLE = "We can't reach the shop service right now. Please try again in a few minutes."


class BranchForm(forms.Form):
    name = forms.CharField(
        label="Branch name", min_length=2, max_length=100,
        help_text="What customers see after your restaurant's name, for example Hamra.",
    )
    address = forms.CharField(
        label="Street address", min_length=5, max_length=255,
        help_text="Where customers pick up from this branch.",
        widget=forms.TextInput(attrs={"autocomplete": "street-address"}),
    )
    area = AreaField()
    # LP-29: a new offer's pickup end starts at this time.
    closing_time = forms.TimeField(
        label="Closing time (optional)", required=False,
        help_text="When this branch closes, Lebanon time. New offers end pickup then by default.",
        widget=forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
    )

    def __init__(self, *args, current_area=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["area"].choices = area_choices(current_area)

    def payload(self, had_closing_time=False):
        """What Marketplace gets. The closing time goes as "HH:MM" when given,
        as None only to clear one the branch had, and is left out otherwise."""
        data = dict(self.cleaned_data)
        closing = data.pop("closing_time", None)
        if closing:
            data["closing_time"] = closing.strftime("%H:%M")
        elif had_closing_time:
            data["closing_time"] = None
        return data


class DeliveryForm(forms.Form):
    """LP-94: whether a branch delivers, its fee and the areas it delivers to
    (from the website's Lebanon list). Marketplace checks it again."""

    delivery_enabled = forms.BooleanField(label="This branch delivers", required=False)
    delivery_fee = forms.DecimalField(
        label="Delivery fee (USD)", min_value=0, max_value=100, decimal_places=2, required=False,
        help_text="Paid in cash on delivery, with the food. It can be 0.",
    )
    delivery_areas = forms.MultipleChoiceField(
        label="Areas you deliver to", required=False,
        widget=forms.SelectMultiple(attrs={"size": 8}),
        help_text="Hold Ctrl (Cmd on a Mac) to pick several.",
    )

    def __init__(self, *args, current_areas=(), **kwargs):
        super().__init__(*args, **kwargs)
        choices = list(grouped_choices())
        known = {value for _, group in choices for value, _ in group}
        older = [(area, area) for area in current_areas or () if area not in known]
        self.fields["delivery_areas"].choices = ([("Your current areas", older)] if older else []) + choices

    def clean(self):
        data = super().clean()
        if data.get("delivery_enabled"):
            if data.get("delivery_fee") is None:
                self.add_error("delivery_fee", "Set a delivery fee (it can be 0) to turn delivery on.")
            if not data.get("delivery_areas"):
                self.add_error("delivery_areas", "Choose at least one area you deliver to.")
        return data

    def payload(self):
        data = self.cleaned_data
        fee = data.get("delivery_fee")
        return {"delivery_enabled": bool(data.get("delivery_enabled")),
                "delivery_fee": f"{fee:.2f}" if fee is not None else None,
                "delivery_areas": list(data.get("delivery_areas") or [])}


def delivery_summary(branch):
    """ "Delivers to Hamra, Verdun · $2.00 fee", or "Pickup only"."""
    if not branch.get("delivery_enabled"):
        return "Pickup only"
    areas = ", ".join(branch.get("delivery_areas") or [])
    return f"Delivers to {areas} · ${branch.get('delivery_fee')} fee"


def short_time(value):
    """ "22:00:00" -> "22:00"; nothing -> "". """
    return str(value)[:5] if value else ""


def why_not_removable(branch, count):
    """Why a branch can't be removed now, or "" if it can."""
    if count <= 1:
        return "Your restaurant needs at least one branch."
    if branch.get("draft_offers"):
        return "It has draft offers. Move them to another branch first."
    if branch.get("live_offers"):
        return "It has offers customers can still order. You can remove it after they end."
    return ""


def load_branches(request):
    try:
        status, data = authenticated_call(request, services.my_branches)
    except ServiceUnavailable:
        return None
    return data if status == 200 and isinstance(data, list) else None


def page(request, branches, add_form=None, edit_forms=None, status=200, delivery_forms=None):
    edit_forms = edit_forms or {}
    delivery_forms = delivery_forms or {}
    rows = [
        {
            **branch,
            # LP-94: the branch's delivery settings.
            "delivery_form": delivery_forms.get(branch["id"]) or DeliveryForm(
                prefix=f"delivery-{branch['id']}",
                initial={"delivery_enabled": bool(branch.get("delivery_enabled")),
                         "delivery_fee": branch.get("delivery_fee"),
                         "delivery_areas": branch.get("delivery_areas") or []},
                current_areas=branch.get("delivery_areas") or [],
            ),
            "delivery_open": branch["id"] in delivery_forms,
            "delivery_summary": delivery_summary(branch),
            "form": edit_forms.get(branch["id"]) or BranchForm(
                prefix=f"branch-{branch['id']}",
                initial={
                    **{key: branch.get(key, "") for key in ("name", "address", "area")},
                    "closing_time": short_time(branch.get("closing_time")),
                },
                current_area=branch.get("area"),
            ),
            "open": branch["id"] in edit_forms,
            "closes_at": short_time(branch.get("closing_time")),
            "blocked": why_not_removable(branch, len(branches)),
        }
        for branch in branches
    ]
    can_add = len(branches) < MAX_BRANCHES
    return render(request, "frontend/branches.html", {
        "branches": rows,
        "can_add": can_add,
        "add_form": add_form or (BranchForm(prefix="new") if can_add else None),
        "add_open": add_form is not None,
        "max_branches": MAX_BRANCHES,
    }, status=status)


def show_marketplace_errors(form, body):
    for field, problems in (body or {}).items():
        problems = problems if isinstance(problems, list) else [str(problems)]
        form.add_error(field if field in form.fields else None, problems)


@operator_required
@require_http_methods(["GET", "POST"])
@approved_shop_required
def branches(request):
    current = load_branches(request)
    if current is None:
        messages.error(request, UNAVAILABLE)
        return redirect("workspace")

    if request.method != "POST":
        return page(request, current)

    # Already 3 (another tab, a double click): say so instead of trying.
    if len(current) >= MAX_BRANCHES:
        messages.error(request, f"You already have {MAX_BRANCHES} branches, the most a restaurant can have.")
        return redirect("branches")

    form = BranchForm(request.POST, prefix="new")
    if not form.is_valid():
        return page(request, current, add_form=form, status=400)
    try:
        status, body = authenticated_call(request, services.add_branch, form.payload())
    except ServiceUnavailable:
        form.add_error(None, UNAVAILABLE)
        return page(request, current, add_form=form, status=503)
    if status != 201:
        show_marketplace_errors(form, body)
        return page(request, current, add_form=form, status=400)
    messages.success(request, f"Branch {form.cleaned_data['name']} added.")
    return redirect("branches")


@operator_required
@require_POST
@approved_shop_required
def edit_branch(request, branch_id):
    current = load_branches(request)
    if current is None:
        messages.error(request, UNAVAILABLE)
        return redirect("workspace")
    branch = next((item for item in current if item.get("id") == branch_id), None)
    if branch is None:
        messages.error(request, "That branch wasn't found.")
        return redirect("branches")

    form = BranchForm(request.POST, prefix=f"branch-{branch_id}", current_area=branch.get("area"))
    if not form.is_valid():
        return page(request, current, edit_forms={branch_id: form}, status=400)
    try:
        status, body = authenticated_call(request, services.update_branch, branch_id,
                                             form.payload(had_closing_time=bool(branch.get("closing_time"))))
    except ServiceUnavailable:
        form.add_error(None, UNAVAILABLE)
        return page(request, current, edit_forms={branch_id: form}, status=503)
    if status != 200:
        show_marketplace_errors(form, body)
        return page(request, current, edit_forms={branch_id: form}, status=400)
    messages.success(request, "Branch saved. Draft offers there use the new address; live offers keep theirs.")
    return redirect("branches")


@operator_required
@require_POST
@approved_shop_required
def edit_delivery(request, branch_id):
    """LP-94: turn delivery on or off for one branch, with its fee and areas."""
    current = load_branches(request)
    if current is None:
        messages.error(request, UNAVAILABLE)
        return redirect("workspace")
    branch = next((item for item in current if item.get("id") == branch_id), None)
    if branch is None:
        messages.error(request, "That branch wasn't found.")
        return redirect("branches")

    form = DeliveryForm(request.POST, prefix=f"delivery-{branch_id}", current_areas=branch.get("delivery_areas") or [])
    if not form.is_valid():
        return page(request, current, delivery_forms={branch_id: form}, status=400)
    try:
        status, body = authenticated_call(request, services.update_branch, branch_id, form.payload())
    except ServiceUnavailable:
        form.add_error(None, UNAVAILABLE)
        return page(request, current, delivery_forms={branch_id: form}, status=503)
    if status != 200:
        show_marketplace_errors(form, body)
        return page(request, current, delivery_forms={branch_id: form}, status=400)
    messages.success(request, "Delivery is on for this branch." if form.cleaned_data["delivery_enabled"]
                     else "This branch is pickup only.")
    return redirect("branches")


@operator_required
@require_POST
@approved_shop_required
def remove_branch(request, branch_id):
    try:
        status, body = authenticated_call(request, services.remove_branch, branch_id)
    except ServiceUnavailable:
        messages.error(request, UNAVAILABLE)
        return redirect("branches")
    if status == 204:
        messages.success(request, "Branch removed.")
    elif status == 404:
        messages.error(request, "That branch wasn't found.")
    else:
        detail = body.get("detail") if isinstance(body, dict) else None
        messages.error(request, detail or "That branch can't be removed right now.")
    return redirect("branches")
