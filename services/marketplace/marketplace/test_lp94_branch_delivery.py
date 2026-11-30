"""LP-94: per branch, the restaurant turns delivery on or off, sets a fee and
picks the areas it delivers to; every offer tells checkout what its branch does."""

from decimal import Decimal

from django.urls import reverse

from .branch_service import DELIVERY_NEEDS_AREAS, DELIVERY_NEEDS_FEE, delivers_to
from .models import Branch
from .test_browse import make_listing
from .test_lp68_branches import LIST_URL, OTHER_OWNER, BranchTestCase, branch_url

ON = {"delivery_enabled": True, "delivery_fee": "2.50", "delivery_areas": ["Hamra", "Verdun"]}


class BranchDeliverySettingsTests(BranchTestCase):
    def test_a_new_branch_is_pickup_only(self):
        self.assertFalse(self.main.delivery_enabled)
        self.assertEqual(self.client.get(LIST_URL).json()[0]["delivery_enabled"], False)

    def test_the_owner_turns_delivery_on_with_a_fee_and_areas(self):
        response = self.client.patch(branch_url(self.main), ON, format="json")
        self.assertEqual(response.status_code, 200)
        self.main.refresh_from_db()
        self.assertTrue(self.main.delivery_enabled)
        self.assertEqual(self.main.delivery_fee, Decimal("2.50"))
        self.assertEqual(self.main.delivery_areas, ["Hamra", "Verdun"])
        listed = self.client.get(LIST_URL).json()[0]
        self.assertEqual((listed["delivery_enabled"], listed["delivery_fee"], listed["delivery_areas"]),
                         (True, "2.50", ["Hamra", "Verdun"]))

    def test_delivery_needs_a_fee_and_an_area(self):
        no_fee = self.client.patch(branch_url(self.main), {"delivery_enabled": True, "delivery_areas": ["Hamra"]},
                                   format="json")
        no_area = self.client.patch(branch_url(self.main), {"delivery_enabled": True, "delivery_fee": "1.00"},
                                    format="json")
        self.assertEqual((no_fee.status_code, no_fee.json()), (400, {"delivery_fee": DELIVERY_NEEDS_FEE}))
        self.assertEqual((no_area.status_code, no_area.json()), (400, {"delivery_areas": DELIVERY_NEEDS_AREAS}))
        self.main.refresh_from_db()
        self.assertFalse(self.main.delivery_enabled)

    def test_a_free_delivery_is_allowed_but_not_a_negative_or_huge_fee(self):
        self.assertEqual(self.client.patch(branch_url(self.main), {**ON, "delivery_fee": "0"},
                                           format="json").status_code, 200)
        for fee in ("-1", "100.01", "abc"):
            with self.subTest(fee=fee):
                self.assertEqual(self.client.patch(branch_url(self.main), {**ON, "delivery_fee": fee},
                                                   format="json").status_code, 400)

    def test_areas_are_kept_once_each(self):
        self.client.patch(branch_url(self.main), {**ON, "delivery_areas": ["Hamra", " hamra ", "Verdun"]},
                          format="json")
        self.main.refresh_from_db()
        self.assertEqual(self.main.delivery_areas, ["Hamra", "Verdun"])

    def test_the_owner_turns_delivery_off_again(self):
        self.client.patch(branch_url(self.main), ON, format="json")
        response = self.client.patch(branch_url(self.main), {"delivery_enabled": False}, format="json")
        self.assertEqual(response.status_code, 200)
        self.main.refresh_from_db()
        self.assertFalse(self.main.delivery_enabled)

    def test_a_new_branch_can_deliver_from_the_start(self):
        response = self.client.post(LIST_URL, {"name": "Verdun", "address": "1 Verdun Street, Beirut",
                                               "area": "Verdun", **ON}, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertTrue(Branch.objects.get(pk=response.json()["id"]).delivery_enabled)

    def test_another_owner_cannot_change_it(self):
        self.as_owner(OTHER_OWNER)
        self.assertEqual(self.client.patch(branch_url(self.main), ON, format="json").status_code, 404)

    def test_editing_name_or_address_leaves_delivery_as_it_was(self):
        self.client.patch(branch_url(self.main), ON, format="json")
        self.client.patch(branch_url(self.main), {"address": "99 New Street, Beirut"}, format="json")
        self.main.refresh_from_db()
        self.assertEqual((self.main.delivery_enabled, self.main.delivery_areas), (True, ["Hamra", "Verdun"]))

    def test_delivers_to_matches_areas_ignoring_case(self):
        self.client.patch(branch_url(self.main), ON, format="json")
        self.main.refresh_from_db()
        self.assertTrue(delivers_to(self.main, "hamra"))
        self.assertFalse(delivers_to(self.main, "Jounieh"))
        self.assertFalse(delivers_to(None, "Hamra"))


class OffersTellCheckoutAboutDeliveryTests(BranchTestCase):
    def offer(self):
        listing = make_listing(self.shop, branch=self.main)
        return self.client.get(reverse("listing_detail", args=[listing.pk])).json()

    def test_a_pickup_only_branch_says_so(self):
        self.assertEqual(self.offer()["delivery"], {"enabled": False, "fee": None, "areas": []})

    def test_a_delivering_branch_sends_its_fee_and_areas(self):
        self.client.patch(branch_url(self.main), ON, format="json")
        self.assertEqual(self.offer()["delivery"], {"enabled": True, "fee": "2.50", "areas": ["Hamra", "Verdun"]})

    def test_the_branch_block_itself_is_unchanged(self):
        self.client.patch(branch_url(self.main), ON, format="json")
        self.assertEqual(set(self.offer()["branch"]), {"id", "name", "address", "area"})
