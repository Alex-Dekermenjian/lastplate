"""LP-97: Add to cart, with a quantity, on the offer page; the View cart bar;
the one-restaurant-per-cart message; Reserve exactly as before."""

from django.urls import reverse

from .cart import CART_KEY
from .test_accounts import patch_service
from .test_browse_offers import offer
from .test_lp56_login_signup import OPERATOR
from .test_lp83_offer_page_reserve import DONUTS, ORDER, OfferPageTestCase

OTHER_SHOP_BREAD = offer(id=60, title="Bread Bag", discounted_price="3.00", free_quantity=5,
                         shop={"id": 4, "name": "Olive Tree", "area": "Achrafieh"})


class OfferAddToCartTests(OfferPageTestCase):
    def add(self, quantity=None, data=DONUTS, **extra):
        post = {**({"quantity": quantity} if quantity is not None else {}), **extra}
        url = f"{reverse('cart-add', args=[data['id']])}?back={self.url}"
        with patch_service("listing_offer", return_value=(200, data)):
            return self.client.post(url, post)

    def lines(self):
        return self.client.session.get(CART_KEY, {}).get("lines", {})

    def empty_cart(self):
        session = self.client.session
        session.pop(CART_KEY, None)
        session.save()

    def test_the_offer_page_has_add_to_cart_with_a_quantity_next_to_reserve(self):
        response = self.page()
        self.assertContains(response, ">Reserve</button>")
        self.assertContains(response, 'class="offer-add-to-cart"')
        self.assertContains(response, f'action="{reverse("cart-add", args=[42])}?back=')
        self.assertContains(response, '<select name="quantity" id="cart-quantity">')
        self.assertContains(response, '<option value="3">3</option>', count=2)  # Reserve and Add to cart

    def test_adding_puts_the_chosen_quantity_in_the_cart(self):
        response = self.add(quantity="2")
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.assertEqual(self.lines(), {"42": 2})

    def test_adding_again_adds_up_but_never_above_what_is_left(self):
        self.add(quantity="2")
        self.add(quantity="2")
        self.assertEqual(self.lines(), {"42": 3})  # only 3 left

    def test_the_restaurant_pages_add_button_still_adds_one(self):
        self.add()
        self.assertEqual(self.lines(), {"42": 1})

    def test_a_bad_quantity_counts_as_one(self):
        for quantity in ("abc", "0", "-4"):
            self.empty_cart()
            with self.subTest(quantity=quantity):
                self.add(quantity=quantity)
                self.assertEqual(self.lines(), {"42": 1})

    def test_the_view_cart_bar_shows_count_and_total_once_the_cart_has_items(self):
        self.assertNotContains(self.page(), "View cart")
        self.add(quantity="2")
        response = self.page()
        self.assertContains(response, 'class="cart-bar"')
        self.assertContains(response, "2 items · $3.00")
        self.assertContains(response, "View cart")

    def test_one_restaurant_per_cart_message_keeps_the_quantity(self):
        self.add(quantity="1", data=OTHER_SHOP_BREAD)
        response = self.add(quantity="2")
        self.assertContains(response, "Start a new cart?")
        self.assertContains(response, "Your cart from Olive Tree will be cleared.")
        self.assertContains(response, 'name="quantity" value="2"')
        self.assertEqual(self.lines(), {"60": 1})  # nothing changed yet
        self.add(quantity="2", start_new="1")
        self.assertEqual(self.lines(), {"42": 2})

    def test_reserve_still_works_exactly_as_before(self):
        _, call, key = self.press(quantity=2)
        self.assertEqual(call.call_args[0][1], key)
        self.assertEqual([(line["listing_id"], line["quantity"]) for line in call.call_args[0][2]], [(42, 2)])
        self.assertEqual(self.lines(), {})  # Reserve never touches the cart
        self.assertEqual(ORDER["status"], "CONFIRMED")

    def test_restaurants_see_neither_reserve_nor_add_to_cart(self):
        self.sign_in_as(OPERATOR)
        response = self.page()
        self.assertNotContains(response, "Add to cart")
        self.assertNotContains(response, "View cart")
