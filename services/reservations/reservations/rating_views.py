"""LP-81: the ratings API.

POST /api/reservations/{ref}/rating     (customer token) {"stars": 4, "comment": "..."}
    201 the rating; 400 invalid_stars / comment_too_long; 404 not your order;
    409 not_paid, already_rated or rating_closed (7 days after paying).
GET  /api/ratings/summary?shop_ids=1,2  (public)
    {"summaries": {"1": {"average": 4.3, "count": 27}, "2": {"average": null, "count": 0}}}
GET  /api/ratings/reviews?shop_id=1     (public)
    {"reviews": [...]}: the newest comments, never a hidden one.
GET  /api/admin/ratings                 (admin token) every comment, hidden or not
POST /api/admin/ratings/{ref}/hide      (admin token) hide an abusive comment
POST /api/admin/ratings/{ref}/unhide    (admin token) show it again

Restaurants and the admin get 403 when they try to rate; no token gets 401.
"""

from django.views.decorators.cache import never_cache
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from . import ratings
from .authentication import IsAdmin, IsCustomer
from .ratings import RatingRefused


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsCustomer])
def rate(request, ref):
    data = request.data if isinstance(request.data, dict) else {}
    try:
        rating = ratings.rate_order(ref, request.user.id, data.get("stars"), data.get("comment"))
    except RatingRefused as refused:
        return Response(refused.body, status=refused.http_status)
    return Response(ratings.rating_data(rating), status=201)


def _positive_int(text):
    try:
        number = int(text)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


@never_cache
@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def summary(request):
    raw = [part.strip() for part in (request.query_params.get("shop_ids") or "").split(",") if part.strip()]
    shop_ids = [_positive_int(part) for part in raw]
    if not shop_ids or None in shop_ids or len(shop_ids) > ratings.MAX_SHOPS:
        return Response({"code": "invalid_request",
                         "detail": f"shop_ids must be 1 to {ratings.MAX_SHOPS} shop numbers, separated by commas."},
                        status=400)
    return Response({"summaries": {str(shop_id): value for shop_id, value in ratings.summaries(set(shop_ids)).items()}})


@never_cache
@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def reviews(request):
    shop_id = _positive_int(request.query_params.get("shop_id"))
    if shop_id is None:
        return Response({"code": "invalid_request", "detail": "shop_id must be a shop number."}, status=400)
    return Response({"reviews": ratings.public_reviews(shop_id)})


@never_cache
@api_view(["GET"])
@permission_classes([IsAuthenticated, IsAdmin])
def admin_ratings(request):
    return Response({"ratings": ratings.admin_reviews()})


def _hide(request, ref, hidden):
    try:
        rating = ratings.set_hidden(ref, request.user.id, hidden)
    except RatingRefused as refused:
        return Response(refused.body, status=refused.http_status)
    return Response(ratings.admin_review(rating))


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsAdmin])
def hide(request, ref):
    return _hide(request, ref, True)


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsAdmin])
def unhide(request, ref):
    return _hide(request, ref, False)
