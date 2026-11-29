"""LP-91: Reservations writes one JSON line per request, keeps the caller's
X-Request-ID, passes it on to Marketplace, and never logs tokens or
pickup codes."""

import io
import json
from unittest import mock

from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from rest_framework.test import APIClient

from config.request_log import RequestLogMiddleware

from . import marketplace_client as market
from .models import Status
from .test_lp19_checkout import PUBLIC_PEM, token
from .test_lp52_impact import order_with


class FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@override_settings(JWT_PUBLIC_KEY=PUBLIC_PEM)
class RequestLogTests(TestCase):
    def test_one_line_with_the_incoming_id_and_no_token_or_pickup_code(self):
        order = order_with(Status.CONFIRMED)
        access = token()
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        with self.assertLogs("lastplate.requests", level="INFO") as logs:
            response = client.get(f"/api/reservations/{order.reservation_ref}", HTTP_X_REQUEST_ID="web-abc123")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["pickup_code"], order.pickup_code)
        self.assertEqual(response["X-Request-ID"], "web-abc123")
        self.assertEqual(len(logs.records), 1)
        text = logs.records[0].getMessage()
        line = json.loads(text)
        self.assertEqual({k: line[k] for k in ("request_id", "service", "method", "status")},
                         {"request_id": "web-abc123", "service": "reservations", "method": "GET", "status": 200})
        for secret in (order.pickup_code, access, "Bearer"):
            self.assertNotIn(secret, text)

    @override_settings(MARKETPLACE_SERVICE_URL="http://marketplace:8000")
    def test_the_id_goes_on_to_marketplace(self):
        sent = []

        def fake_urlopen(request, timeout=None):
            sent.append(request.get_header("X-request-id"))
            return FakeResponse(b'{"id": 1}')

        def view(request):
            market.read_offer(1)
            return HttpResponse("ok")

        with mock.patch("reservations.marketplace_client.urlopen", side_effect=fake_urlopen), \
                self.assertLogs("lastplate.requests", level="INFO"):
            RequestLogMiddleware(view)(RequestFactory().get("/x", HTTP_X_REQUEST_ID="click-9"))
            RequestLogMiddleware(view)(RequestFactory().get("/x"))
        self.assertEqual(sent[0], "click-9")
        self.assertRegex(sent[1], r"^[0-9a-f]{32}$")

        with mock.patch("reservations.marketplace_client.urlopen", side_effect=fake_urlopen):
            market.read_offer(1)  # outside a request: no ID
        self.assertIsNone(sent[2])
