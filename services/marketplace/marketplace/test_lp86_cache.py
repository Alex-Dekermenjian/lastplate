"""LP-86: the Redis cache for the public browse list and restaurant pages.

Done when:
- hit vs miss: the first read fills the cache from the database, the next
  is answered from Redis without touching the database; TTL is 30-60 s;
- invalidation on each change: publish, edit, take-down, sold out, stock
  adjustment, a reservation holding or releasing units, suspension and
  removal each delete the affected keys (and only those);
- works with Redis down: the pages and every change still work;
- private pages are never cached.

Most tests use FakeRedis (in memory, can be made "down"). RealRedisTests run
against a real Redis when TEST_REDIS_URL is set (CI sets it).
"""

import os
import uuid
from unittest import mock

import redis
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from . import public_cache
from .allocation_service import release, reserve
from .authentication import TokenUser
from .listing_service import publish_listing, withdraw_listing
from .models import Listing
from .moderation import remove_listing, suspend_shop
from .stock_service import adjust_stock
from .test_browse import OPERATOR_ID, make_listing, make_shop


class FakeRedis:
    """Just the Redis commands public_cache uses, kept in memory."""

    def __init__(self):
        self.data, self.sets, self.ttls, self.calls = {}, {}, {}, []
        self.down = False

    def _call(self, name):
        self.calls.append(name)
        if self.down:
            raise redis.exceptions.ConnectionError("Redis is down (test)")

    def get(self, key):
        self._call("get")
        return self.data.get(key)

    def set(self, key, value, ex=None):
        self._call("set")
        self.data[key] = value.encode()
        self.ttls[key] = ex

    def sadd(self, key, *members):
        self._call("sadd")
        self.sets.setdefault(key, set()).update(members)

    def smembers(self, key):
        self._call("smembers")
        return {member.encode() for member in self.sets.get(key, set())}

    def expire(self, key, seconds):
        self._call("expire")

    def delete(self, *keys):
        self._call("delete")
        for key in keys:
            self.data.pop(key, None)
            self.sets.pop(key, None)


def owner_client():
    client = APIClient()
    client.force_authenticate(user=TokenUser(id=OPERATOR_ID, role="SHOP_OPERATOR", is_staff=False))
    return client


class CacheTestCase(TestCase):
    def setUp(self):
        self.redis = FakeRedis()
        settings = self.settings(REDIS_URL="redis://fake:6379/0", PUBLIC_CACHE_ENABLED=True,
                                 REDIS_CLIENT_FACTORY=lambda: self.redis, REDIS_RETRY_SECONDS=30)
        settings.enable()
        self.addCleanup(settings.disable)
        public_cache.reset()
        self.addCleanup(public_cache.reset)
        self.shop = make_shop()
        self.other_shop = make_shop(operator_user_id=OPERATOR_ID + 1, name="Other Bakery")
        self.listing = make_listing(self.shop, title="Croissant Box")
        self.other_listing = make_listing(self.other_shop, title="Other Box")

    def browse(self):
        response = APIClient().get(reverse("listings"))
        self.assertEqual(response.status_code, 200)
        return response

    def restaurant(self, shop=None):
        return APIClient().get(reverse("restaurant-page", args=[(shop or self.shop).pk]))

    def titles(self, response):
        data = response.json()
        offers = data if isinstance(data, list) else data["offers"]
        return sorted(offer["title"] for offer in offers)

    def warm(self):
        """Fill both pages and check the next reads are hits."""
        self.browse()
        self.restaurant()
        self.restaurant(self.other_shop)
        self.assertEqual(self.browse()["X-Cache"], "HIT")
        self.assertEqual(self.restaurant()["X-Cache"], "HIT")

    def change(self, action):
        """Run a change as the app does, committing it (on_commit runs)."""
        with self.captureOnCommitCallbacks(execute=True):
            return action()

    def assert_invalidated(self):
        self.assertEqual(self.browse()["X-Cache"], "MISS")
        self.assertEqual(self.restaurant()["X-Cache"], "MISS")
        # Another restaurant's page was not affected.
        self.assertEqual(self.restaurant(self.other_shop)["X-Cache"], "HIT")


class HitAndMissTests(CacheTestCase):
    def test_first_read_is_a_miss_then_hits_skip_the_database(self):
        first = self.browse()
        self.assertEqual(first["X-Cache"], "MISS")
        with self.assertNumQueries(0):
            second = self.browse()
        self.assertEqual(second["X-Cache"], "HIT")
        self.assertEqual(first.json(), second.json())
        self.assertEqual(self.titles(second), ["Croissant Box", "Other Box"])

    def test_restaurant_page_is_cached_per_restaurant(self):
        self.assertEqual(self.restaurant()["X-Cache"], "MISS")
        with self.assertNumQueries(0):
            hit = self.restaurant()
        self.assertEqual(hit["X-Cache"], "HIT")
        self.assertEqual(hit.json()["shop"]["name"], "Cedar Bakery")
        self.assertEqual(self.restaurant(self.other_shop)["X-Cache"], "MISS")

    def test_entries_live_30_to_60_seconds_with_jitter(self):
        self.browse()
        self.restaurant()
        stored = list(self.redis.ttls.values())
        self.assertTrue(stored and all(30 <= ttl <= 60 for ttl in stored), stored)
        ttls = {public_cache.ttl_seconds() for _ in range(300)}
        self.assertTrue(min(ttls) >= 30 and max(ttls) <= 60)
        self.assertGreater(len(ttls), 5)  # jitter: not all the same

    def test_an_unknown_restaurant_is_not_cached(self):
        response = APIClient().get(reverse("restaurant-page", args=[99999]))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.redis.data, {})

    def test_a_broken_entry_is_a_miss_and_is_replaced(self):
        self.browse()
        key = next(iter(self.redis.data))
        self.redis.data[key] = b"{not json"
        self.assertEqual(self.browse()["X-Cache"], "MISS")
        self.assertEqual(self.browse()["X-Cache"], "HIT")

    def test_a_moved_demo_clock_does_not_read_another_times_entry(self):
        self.browse()
        with mock.patch("config.demo_clock.offset_seconds", return_value=3600):
            self.assertEqual(self.browse()["X-Cache"], "MISS")
        self.assertEqual(self.browse()["X-Cache"], "HIT")

    @override_settings(REDIS_URL="")
    def test_without_redis_configured_nothing_is_cached(self):
        self.assertEqual(self.browse()["X-Cache"], "BYPASS")
        self.assertEqual(self.browse()["X-Cache"], "BYPASS")

    @override_settings(PUBLIC_CACHE_ENABLED=False)
    def test_the_cache_can_be_switched_off(self):
        self.assertEqual(self.browse()["X-Cache"], "BYPASS")
        self.assertEqual(self.redis.calls, [])


class InvalidationTests(CacheTestCase):
    def test_publish_deletes_the_keys(self):
        draft = make_listing(self.shop, title="New Box", status=Listing.Status.DRAFT)
        self.warm()
        self.change(lambda: publish_listing(draft.pk, self.shop.pk, shop_approved=True, profile_complete=True))
        self.assert_invalidated()
        self.assertIn("New Box", self.titles(self.browse()))

    def test_edit_deletes_the_keys(self):
        self.warm()

        def edit():
            self.listing.title = "Croissant Box (bigger)"
            self.listing.save()
        self.change(edit)
        self.assert_invalidated()
        self.assertIn("Croissant Box (bigger)", self.titles(self.restaurant()))

    def test_take_down_deletes_the_keys(self):
        self.warm()
        self.change(lambda: withdraw_listing(self.listing.pk, self.shop.pk))
        self.assert_invalidated()
        self.assertNotIn("Croissant Box", self.titles(self.browse()))

    def test_sold_out_from_the_owner_api_deletes_the_keys(self):
        self.warm()
        response = self.change(lambda: owner_client().post(
            reverse("listing_sold_out", args=[self.listing.pk]), {}, format="json"))
        self.assertEqual(response.status_code, 201, response.content)
        self.assert_invalidated()
        # LP-69: a sold-out offer stays in the list (shown last, "Sold out") until its
        # pickup window ends, so the fresh list has it with no units left.
        item = next(item for item in self.browse().json() if item["title"] == "Croissant Box")
        self.assertEqual(item["free_quantity"], 0)

    def test_stock_adjustment_from_the_owner_api_deletes_the_keys(self):
        self.warm()
        response = self.change(lambda: owner_client().post(
            reverse("listing_stock_adjustments", args=[self.listing.pk]),
            {"quantity_change": 3, "reason": "Baked more"}, format="json"))
        self.assertEqual(response.status_code, 201, response.content)
        self.assert_invalidated()
        offer = next(o for o in self.browse().json() if o["id"] == self.listing.pk)
        self.assertEqual(offer["free_quantity"], 8)

    def test_a_reservation_holding_and_releasing_units_deletes_the_keys(self):
        ref = uuid.uuid4()
        self.warm()
        self.change(lambda: reserve(ref, self.listing.pk, 2, self.listing.terms_revision))
        self.assert_invalidated()
        offer = next(o for o in self.browse().json() if o["id"] == self.listing.pk)
        self.assertEqual(offer["free_quantity"], 3)

        self.warm()
        self.change(lambda: release(ref, self.listing.pk))
        self.assert_invalidated()

    def test_admin_suspension_and_removal_delete_the_keys(self):
        self.warm()
        self.change(lambda: remove_listing(self.listing.pk, "Not food", admin_user_id=1))
        self.assert_invalidated()

        self.warm()
        self.change(lambda: suspend_shop(self.shop.pk, "Complaints", admin_user_id=1))
        self.assertEqual(self.browse()["X-Cache"], "MISS")
        self.assertEqual(self.restaurant().status_code, 404)

    def test_keys_stay_until_the_change_is_committed(self):
        self.warm()
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                adjust_stock(self.listing.pk, self.shop.pk, 1, "One more", OPERATOR_ID)
                # Not committed yet: nothing deleted yet.
                self.assertEqual(self.browse()["X-Cache"], "HIT")
        self.assertEqual(self.browse()["X-Cache"], "MISS")


class RedisDownTests(CacheTestCase):
    def test_pages_and_changes_still_work_when_redis_is_down(self):
        self.redis.down = True
        response = self.browse()
        self.assertEqual(response["X-Cache"], "BYPASS")
        self.assertEqual(self.titles(response), ["Croissant Box", "Other Box"])
        self.assertEqual(self.restaurant().status_code, 200)

        response = self.change(lambda: owner_client().post(
            reverse("listing_stock_adjustments", args=[self.listing.pk]),
            {"quantity_change": 1, "reason": "One more"}, format="json"))
        self.assertEqual(response.status_code, 201)

    def test_after_a_failure_redis_is_left_alone_for_a_while(self):
        self.redis.down = True
        self.browse()
        calls = len(self.redis.calls)
        for _ in range(5):
            self.assertEqual(self.browse()["X-Cache"], "BYPASS")
        self.assertEqual(len(self.redis.calls), calls)

    @override_settings(REDIS_RETRY_SECONDS=0)
    def test_the_cache_comes_back_when_redis_does(self):
        self.redis.down = True
        self.assertEqual(self.browse()["X-Cache"], "BYPASS")
        self.redis.down = False
        self.assertEqual(self.browse()["X-Cache"], "MISS")
        self.assertEqual(self.browse()["X-Cache"], "HIT")

    @override_settings(REDIS_URL="redis://127.0.0.1:1/0", REDIS_CLIENT_FACTORY=None, REDIS_TIMEOUT_SECONDS=0.2)
    def test_a_real_client_with_nothing_listening_still_serves_pages(self):
        public_cache.reset()
        response = self.browse()
        self.assertEqual(response["X-Cache"], "BYPASS")
        self.assertEqual(self.titles(response), ["Croissant Box", "Other Box"])


class PrivatePagesNeverCachedTests(CacheTestCase):
    def call_as(self, role, url):
        client = APIClient()
        client.force_authenticate(user=TokenUser(id=OPERATOR_ID, role=role, is_staff=role == "ADMIN"))
        return client.get(url)

    def test_private_and_live_pages_never_touch_the_cache(self):
        private = [
            ("CUSTOMER", reverse("favourite-shops")),
            ("CUSTOMER", reverse("favourite-offers")),
            ("CUSTOMER", reverse("my_peeks") + f"?listings={self.listing.pk}"),
            ("CUSTOMER", reverse("listing_peek", args=[self.listing.pk])),
            ("SHOP_OPERATOR", reverse("my_listings")),
            ("SHOP_OPERATOR", reverse("shop-me")),
            ("SHOP_OPERATOR", reverse("listing_stock_adjustments", args=[self.listing.pk])),
            ("SHOP_OPERATOR", reverse("listing_original_photo", args=[self.listing.pk])),
            ("ADMIN", reverse("admin-summary")),
            ("ADMIN", reverse("admin-shops")),
            ("ADMIN", reverse("admin-shop-listings", args=[self.shop.pk])),
        ]
        for role, url in private:
            with self.subTest(url=url):
                self.assertNotIn("X-Cache", self.call_as(role, url))
        # The single offer read at checkout is public but must stay live.
        response = APIClient().get(reverse("listing_detail", args=[self.listing.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("X-Cache", response)
        self.assertEqual(self.redis.calls, [])
        self.assertEqual(self.redis.data, {})

    def test_a_token_on_a_cached_page_changes_nothing_and_is_never_stored(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer some-customer-token")
        self.assertEqual(client.get(reverse("listings"))["X-Cache"], "MISS")
        self.assertEqual(APIClient().get(reverse("listings"))["X-Cache"], "HIT")
        for value in self.redis.data.values():
            self.assertNotIn(b"some-customer-token", value)


@override_settings(PUBLIC_CACHE_ENABLED=True, REDIS_CLIENT_FACTORY=None)
class RealRedisTests(TestCase):
    """The same hit, miss and delete against a real Redis (skipped without one)."""

    def setUp(self):
        url = os.environ.get("TEST_REDIS_URL", "")
        if not url:
            self.skipTest("TEST_REDIS_URL is not set")
        settings = self.settings(REDIS_URL=url)
        settings.enable()
        self.addCleanup(settings.disable)
        public_cache.reset()
        self.addCleanup(public_cache.reset)
        self.real = redis.Redis.from_url(url)
        for key in self.real.scan_iter(public_cache.PREFIX + "*"):
            self.real.delete(key)
        self.shop = make_shop()
        self.listing = make_listing(self.shop)

    def test_hit_miss_and_invalidation_with_real_redis(self):
        url = reverse("listings")
        self.assertEqual(APIClient().get(url)["X-Cache"], "MISS")
        self.assertEqual(APIClient().get(url)["X-Cache"], "HIT")
        ttl = self.real.ttl(public_cache.PREFIX + "browse:t0")
        self.assertTrue(30 <= ttl <= 60, ttl)
        with self.captureOnCommitCallbacks(execute=True):
            adjust_stock(self.listing.pk, self.shop.pk, 1, "One more", OPERATOR_ID)
        self.assertEqual(APIClient().get(url)["X-Cache"], "MISS")
