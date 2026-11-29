"""LP-91: request IDs and request log lines in the web frontend.

Done when:
- web makes an X-Request-ID for each request and sends it on every call to
  the services (all calls made for one page carry the same ID);
- an incoming X-Request-ID is kept (a malformed one is replaced);
- one JSON log line per request: request id, service, path, status,
  duration in ms;
- passwords, tokens and pickup codes never reach the log.
"""

import io
import json
from unittest import mock

from django.test import TestCase
from django.urls import reverse

from . import services


class FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def log_lines(logs):
    return [json.loads(record.getMessage()) for record in logs.records]


def recording_urlopen(sent, body=b"[]"):
    def fake_urlopen(request, timeout=None):
        sent.append(request.get_header("X-request-id"))
        return FakeResponse(body)
    return fake_urlopen


class RequestIdTests(TestCase):
    def get(self, path, **headers):
        with self.assertLogs("lastplate.requests", level="INFO") as logs:
            response = self.client.get(path, **headers)
        return response, log_lines(logs)

    def test_each_request_gets_a_new_id_on_the_response_and_in_the_log(self):
        first, lines = self.get("/health/live/")
        second, _ = self.get("/health/live/")
        self.assertRegex(first["X-Request-ID"], r"^[0-9a-f]{32}$")
        self.assertNotEqual(first["X-Request-ID"], second["X-Request-ID"])
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertEqual(set(line), {"request_id", "service", "method", "path", "status", "duration_ms"})
        self.assertEqual((line["request_id"], line["service"], line["path"], line["status"]),
                         (first["X-Request-ID"], "web", "/health/live/", 200))
        self.assertIsInstance(line["duration_ms"], float)

    def test_an_incoming_id_is_kept(self):
        response, lines = self.get("/health/live/", HTTP_X_REQUEST_ID="edge-7f3a.42_x")
        self.assertEqual(response["X-Request-ID"], "edge-7f3a.42_x")
        self.assertEqual(lines[0]["request_id"], "edge-7f3a.42_x")

    def test_a_malformed_incoming_id_is_replaced(self):
        for bad in ("has spaces", "x" * 129, "<script>"):
            response, lines = self.get("/health/live/", HTTP_X_REQUEST_ID=bad)
            self.assertRegex(response["X-Request-ID"], r"^[0-9a-f]{32}$", bad)
            self.assertEqual(lines[0]["request_id"], response["X-Request-ID"])

    def test_every_call_to_the_services_carries_the_same_id(self):
        sent = []
        with mock.patch("frontend.services.urlopen", side_effect=recording_urlopen(sent)):
            response, _ = self.get(reverse("browse-offers"), HTTP_X_REQUEST_ID="click-123")
        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(len(sent), 1)
        self.assertEqual(set(sent), {"click-123"})

    def test_a_new_id_is_sent_on_when_none_came_in(self):
        sent = []
        with mock.patch("frontend.services.urlopen", side_effect=recording_urlopen(sent)):
            response, _ = self.get(reverse("browse-offers"))
        self.assertGreaterEqual(len(sent), 1)
        self.assertEqual(set(sent), {response["X-Request-ID"]})

    def test_calls_outside_a_request_send_no_id(self):
        sent = []
        with mock.patch("frontend.services.urlopen", side_effect=recording_urlopen(sent, b"{}")):
            services._call("marketplace", "GET", "/api/listings")
        self.assertEqual(sent, [None])


class NoSecretsInLogsTests(TestCase):
    PASSWORD = "Sup3r-Secret-Pa55word!"
    TOKEN = "eyJhbGciOiJSUzI1NiJ9." + "a" * 60 + "." + "b" * 40
    PICKUP = "K7QX2M"

    def test_passwords_tokens_cookies_and_pickup_codes_are_never_logged(self):
        self.client.cookies["sessionid"] = "session-" + "s" * 30
        with mock.patch("frontend.services.sign_in", return_value=(401, {"detail": "No active account"})), \
                self.assertLogs("lastplate.requests", level="INFO") as logs:
            self.client.post(reverse("login") + f"?token={self.TOKEN}",
                             {"email": "a@example.test", "password": self.PASSWORD},
                             HTTP_AUTHORIZATION=f"Bearer {self.TOKEN}")
            self.client.post(reverse("pickup-code") + f"?code={self.PICKUP}", {"pickup_code": self.PICKUP})
            self.client.get(f"/reset/{self.TOKEN}/")
        text = "\n".join(record.getMessage() for record in logs.records)
        for secret in (self.PASSWORD, self.TOKEN, self.PICKUP, "s" * 30, "Bearer", "a" * 40):
            self.assertNotIn(secret, text)
        self.assertIn("[masked]", text)
        self.assertEqual(len(logs.records), 3)  # one line per request

    def test_only_the_six_fields_are_written(self):
        with mock.patch("frontend.services.sign_in", return_value=(401, {"detail": "No active account"})), \
                self.assertLogs("lastplate.requests", level="INFO") as logs:
            self.client.post(reverse("login"), {"email": "a@example.test", "password": self.PASSWORD})
        self.assertEqual(set(log_lines(logs)[0]),
                         {"request_id", "service", "method", "path", "status", "duration_ms"})
