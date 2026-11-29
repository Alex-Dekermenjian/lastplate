"""LP-91: Marketplace writes one JSON line per request, keeps the caller's
X-Request-ID, and never logs tokens or service keys."""

import json

from django.test import TestCase
from rest_framework.test import APIClient

TOKEN = "eyJhbGciOiJSUzI1NiJ9." + "a" * 60 + "." + "b" * 40
SERVICE_KEY = "test-only-service-key-" + "k" * 30


class RequestLogTests(TestCase):
    def test_one_line_with_the_incoming_id_and_no_token_or_key(self):
        client = APIClient()
        with self.assertLogs("lastplate.requests", level="INFO") as logs:
            response = client.get("/api/listings?secret=" + TOKEN, HTTP_AUTHORIZATION=f"Bearer {TOKEN}",
                                  HTTP_X_SERVICE_KEY=SERVICE_KEY, HTTP_X_REQUEST_ID="web-abc123")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Request-ID"], "web-abc123")
        self.assertEqual(len(logs.records), 1)
        text = logs.records[0].getMessage()
        line = json.loads(text)
        self.assertEqual({k: line[k] for k in ("request_id", "service", "method", "path", "status")},
                         {"request_id": "web-abc123", "service": "marketplace", "method": "GET",
                          "path": "/api/listings", "status": 200})
        self.assertIsInstance(line["duration_ms"], float)
        for secret in (TOKEN, "a" * 40, SERVICE_KEY, "Bearer"):
            self.assertNotIn(secret, text)

    def test_without_an_incoming_id_a_new_one_is_made(self):
        with self.assertLogs("lastplate.requests", level="INFO") as logs:
            response = APIClient().get("/health/live/")
        self.assertRegex(response["X-Request-ID"], r"^[0-9a-f]{32}$")
        self.assertEqual(json.loads(logs.records[0].getMessage())["request_id"], response["X-Request-ID"])
