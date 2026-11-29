"""LP-91: Accounts writes one JSON line per request, keeps the caller's
X-Request-ID, and never logs passwords or tokens."""

import json

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

PASSWORD = "Sup3r-Secret-Pa55word!"


class RequestLogTests(TestCase):
    def test_one_line_with_the_incoming_id_and_no_password_or_tokens(self):
        get_user_model().objects.create_user(email="rana@example.test", password=PASSWORD,
                                             display_name="Rana", role="CUSTOMER")
        client = APIClient()
        with self.assertLogs("lastplate.requests", level="INFO") as logs:
            response = client.post("/api/auth/token/", {"email": "rana@example.test", "password": PASSWORD},
                                   format="json", HTTP_X_REQUEST_ID="web-abc123")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["X-Request-ID"], "web-abc123")
        self.assertEqual(len(logs.records), 1)
        line = json.loads(logs.records[0].getMessage())
        self.assertEqual({k: line[k] for k in ("request_id", "service", "method", "path", "status")},
                         {"request_id": "web-abc123", "service": "accounts", "method": "POST",
                          "path": "/api/auth/token/", "status": 200})
        self.assertIsInstance(line["duration_ms"], float)
        text = logs.records[0].getMessage()
        for secret in (PASSWORD, response.json()["access"], response.json()["refresh"], "rana@example.test"):
            self.assertNotIn(secret, text)

    def test_without_an_incoming_id_a_new_one_is_made(self):
        with self.assertLogs("lastplate.requests", level="INFO") as logs:
            response = APIClient().get("/health/live/")
        self.assertRegex(response["X-Request-ID"], r"^[0-9a-f]{32}$")
        self.assertEqual(json.loads(logs.records[0].getMessage())["request_id"], response["X-Request-ID"])
