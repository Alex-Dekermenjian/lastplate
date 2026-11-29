"""LP-88: load test of the LastPlate website (Locust).

Customers use the site like a phone would, through the web frontend:
- Browsing customers (9 in 10) open the food list, restaurant pages and
  offer pages, without signing in.
- Reserving customers (1 in 10) sign in once, then repeatedly open an offer,
  reserve one unit and cancel it again (so they never reach the limit of 2
  open orders and the stock never runs out).

Reserving customers use the fictional accounts made by scripts/load/run_cases.py:
LOADTEST_EMAIL_PATTERN (with {n}) and LOADTEST_PASSWORD come from the
environment, never from this file. How the four cases are run and measured:
scripts/load/run_cases.py and docs/load-test.md.
"""

import itertools
import os
import random
import re

from locust import HttpUser, between, task

CSRF = re.compile(r'name="csrfmiddlewaretoken" value="([^"]+)"')
REQUEST_KEY = re.compile(r'name="request_key" value="([^"]+)"')
OFFER_LINK = re.compile(r'href="/offers/(\d+)/"')
SHOP_LINK = re.compile(r'href="/restaurants/(\d+)/"')
ORDER_URL = re.compile(r"/orders/([0-9a-f-]{36})/")

_customer_numbers = itertools.count(1)


def ids(pattern, text):
    return sorted({int(found) for found in pattern.findall(text or "")})


class Customer(HttpUser):
    abstract = True

    def on_start(self):
        self.offers, self.shops = [], []
        self.open_food_list()

    def open_food_list(self):
        response = self.client.get("/offers/", name="/offers/")
        self.offers = ids(OFFER_LINK, response.text) or self.offers
        self.shops = ids(SHOP_LINK, response.text) or self.shops


class BrowsingCustomer(Customer):
    weight = 9
    wait_time = between(0.5, 1.5)

    @task(3)
    def food_list(self):
        self.open_food_list()

    @task(4)
    def restaurant_page(self):
        if self.shops:
            self.client.get(f"/restaurants/{random.choice(self.shops)}/", name="/restaurants/[id]/")

    @task(2)
    def offer_page(self):
        if self.offers:
            self.client.get(f"/offers/{random.choice(self.offers)}/", name="/offers/[id]/")


class ReservingCustomer(Customer):
    weight = 1
    wait_time = between(1, 3)

    def on_start(self):
        number = next(_customer_numbers)
        email = os.environ["LOADTEST_EMAIL_PATTERN"].format(n=number)
        page = self.client.get("/login/", name="/login/").text
        token = CSRF.search(page)
        with self.client.post("/login/", name="/login/ (sign in)", catch_response=True, data={
            "csrfmiddlewaretoken": token.group(1) if token else "",
            "email": email, "password": os.environ["LOADTEST_PASSWORD"],
        }) as response:
            if "/login/" in response.url:
                response.failure("sign-in failed")
        super().on_start()

    @task
    def reserve_and_cancel(self):
        if not self.offers:
            self.open_food_list()
            return
        listing = random.choice(self.offers)
        page = self.client.get(f"/offers/{listing}/", name="/offers/[id]/").text
        token, key = CSRF.search(page), REQUEST_KEY.search(page)
        if not (token and key):
            return  # sold out or signed out: nothing to reserve on this page
        with self.client.post(f"/offers/{listing}/reserve/", name="/offers/[id]/reserve/", catch_response=True,
                              data={"csrfmiddlewaretoken": token.group(1), "request_key": key.group(1),
                                    "quantity": "1"}) as response:
            order = ORDER_URL.search(response.url)
            if not order:
                response.failure("not reserved")
                return
        token = CSRF.search(response.text)
        with self.client.post(f"/orders/{order.group(1)}/cancel/", name="/orders/[ref]/cancel/",
                              catch_response=True,
                              data={"csrfmiddlewaretoken": token.group(1) if token else ""}) as cancelled:
            if "Cancelled" not in cancelled.text:
                cancelled.failure("not cancelled")
