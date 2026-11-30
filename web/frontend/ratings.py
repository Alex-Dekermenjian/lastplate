"""LP-81: ratings on the public pages and after pickup.

Reservations owns the ratings and answers the average and count per
restaurant. This module only asks, and turns the answer into the text the
pages show: "★ 4.3 (27)", or "New" when a restaurant has none yet. A page
never fails because ratings are unavailable: it just shows no rating.
"""

from . import services
from .browse_views import lebanon_time

# The home page's "4★ and up" filter.
FILTER_STARS = 4
# Reservations answers at most this many restaurants per call.
SHOPS_PER_CALL = 200
MAX_COMMENT_LENGTH = 300


def stars_text(stars):
    """★★★★☆ for 4."""
    stars = stars if isinstance(stars, int) and not isinstance(stars, bool) and 1 <= stars <= 5 else 0
    return "★" * stars + "☆" * (5 - stars)


def summary_for_display(raw):
    """One restaurant's rating as the pages show it, or None if the answer is not usable."""
    if not isinstance(raw, dict):
        return None
    count, average = raw.get("count"), raw.get("average")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return None
    if count == 0:
        return {"average": None, "count": 0, "text": "New", "is_new": True, "label": "New: no ratings yet"}
    if isinstance(average, bool) or not isinstance(average, (int, float)) or not 1 <= average <= 5:
        return None
    return {"average": float(average), "count": count, "text": f"★ {average:.1f} ({count})", "is_new": False,
            "label": f"Rated {average:.1f} out of 5 by {count} customer{'s' if count != 1 else ''}"}


def shop_summaries(shop_ids):
    """{shop_id: summary} for the restaurants Reservations answered about. Best effort."""
    ids = sorted({shop_id for shop_id in shop_ids if isinstance(shop_id, int) and shop_id > 0})
    found = {}
    for start in range(0, len(ids), SHOPS_PER_CALL):
        try:
            status, data = services.rating_summaries(ids[start:start + SHOPS_PER_CALL])
        except Exception:  # noqa: BLE001 - ratings are a bonus; the page still opens
            continue
        if status != 200 or not isinstance(data, dict) or not isinstance(data.get("summaries"), dict):
            continue
        for key, raw in data["summaries"].items():
            summary = summary_for_display(raw)
            if summary is not None and str(key).isdigit():
                found[int(key)] = summary
    return found


def attach_to_offers(offers):
    """Put each offer's restaurant rating in offer["shop"]["rating"] (None when unknown)."""
    summaries = shop_summaries([offer["shop"].get("id") for offer in offers])
    for offer in offers:
        offer["shop"]["rating"] = summaries.get(offer["shop"].get("id"))
    return offers


def review_for_display(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("stars"), int) or not (raw.get("comment") or "").strip():
        return None
    moment = lebanon_time(raw.get("created_at"))
    return {"stars": raw["stars"], "stars_text": stars_text(raw["stars"]),
            "first_name": raw.get("first_name") or "Customer", "comment": raw["comment"].strip(),
            "date": f"{moment.day} {moment:%b %Y}" if moment else ""}


def shop_reviews(shop_id):
    """The comments anyone may read on a restaurant's page. Best effort."""
    try:
        status, data = services.shop_reviews(shop_id)
    except Exception:  # noqa: BLE001
        return []
    if status != 200 or not isinstance(data, dict) or not isinstance(data.get("reviews"), list):
        return []
    return [review for review in map(review_for_display, data["reviews"]) if review]


def own_rating_for_display(raw):
    """The customer's own rating on their order page, or None."""
    if not isinstance(raw, dict) or not isinstance(raw.get("stars"), int):
        return None
    return {"stars": raw["stars"], "stars_text": stars_text(raw["stars"]), "comment": raw.get("comment") or ""}
