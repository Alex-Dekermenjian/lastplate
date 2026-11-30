"""LP-94: Delivery's internal job API and its isolation."""

import ast
import uuid
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.db import connection
from django.test import TestCase, override_settings

from .models import DeliveryJob, JobStatus

KEY = "test-reservations-to-delivery-key-0123456789"
HEADERS = {"HTTP_X_SERVICE_NAME": "reservations", "HTTP_X_SERVICE_KEY": KEY}


def job_request(**changes):
    body = {
        "order_ref": str(uuid.uuid4()),
        "shop_id": 3,
        "branch_id": 7,
        "customer_user_id": 42,
        "address": "Bliss Street, building 4, floor 2",
        "area": "Hamra",
        "phone": "+961 71 123 456",
        "notes": "Ring twice",
        "fee": "2.50",
        "placed_at": "2026-12-03T12:00:00+02:00",
    }
    body.update(changes)
    return body


@override_settings(INTERNAL_SERVICE_KEYS={"reservations": [KEY]})
class InternalJobApiTests(TestCase):
    def post(self, path, body, **headers):
        return self.client.post(path, body, content_type="application/json", **(headers or HEADERS))

    def test_reservations_creates_a_job_with_every_detail(self):
        body = job_request()
        response = self.post("/internal/jobs", body)
        self.assertEqual(response.status_code, 201)
        job = DeliveryJob.objects.get(order_ref=body["order_ref"])
        self.assertEqual((job.address, job.area, job.phone, job.notes), (
            body["address"], "Hamra", "+961 71 123 456", "Ring twice"))
        self.assertEqual(job.fee, Decimal("2.50"))
        self.assertEqual(job.status, JobStatus.REQUESTED)
        self.assertEqual(response.json()["status_label"], "Waiting for the restaurant")
        self.assertEqual([step["step"] for step in response.json()["steps"]],
                         ["REQUESTED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"])

    def test_a_repeated_create_returns_the_same_job_once(self):
        body = job_request()
        first = self.post("/internal/jobs", body)
        again = self.post("/internal/jobs", body)
        self.assertEqual((first.status_code, again.status_code), (201, 200))
        self.assertEqual(DeliveryJob.objects.filter(order_ref=body["order_ref"]).count(), 1)

    def test_the_same_order_with_other_details_is_refused(self):
        body = job_request()
        self.post("/internal/jobs", body)
        response = self.post("/internal/jobs", {**body, "fee": "9.00"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "order_ref_reused")
        self.assertEqual(DeliveryJob.objects.get(order_ref=body["order_ref"]).fee, Decimal("2.50"))

    def test_bad_details_are_refused(self):
        for change in ({"order_ref": "nope"}, {"address": "x"}, {"phone": "call me"}, {"fee": "-1"},
                       {"fee": "1.234"}, {"shop_id": 0}, {"placed_at": "2026-12-03T12:00:00"}, {"area": ""}):
            with self.subTest(change=change):
                response = self.post("/internal/jobs", job_request(**change))
                self.assertEqual(response.status_code, 400)
        self.assertFalse(DeliveryJob.objects.exists())

    def test_only_reservations_with_its_key_may_call(self):
        body = job_request()
        missing = self.client.post("/internal/jobs", body, content_type="application/json")
        wrong = self.post("/internal/jobs", body, HTTP_X_SERVICE_NAME="reservations", HTTP_X_SERVICE_KEY="wrong")
        stranger = self.post("/internal/jobs", body, HTTP_X_SERVICE_NAME="web", HTTP_X_SERVICE_KEY=KEY)
        self.assertEqual((missing.status_code, wrong.status_code, stranger.status_code), (401, 403, 403))
        self.assertFalse(DeliveryJob.objects.exists())

    def test_a_user_token_is_not_enough_for_internal_endpoints(self):
        response = self.client.post("/internal/jobs", job_request(), content_type="application/json",
                                    HTTP_AUTHORIZATION="Bearer some.user.token")
        self.assertEqual(response.status_code, 401)

    def test_read_a_job(self):
        body = job_request()
        self.post("/internal/jobs", body)
        response = self.client.get(f"/internal/jobs/{body['order_ref']}", **HEADERS)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["fee"], "2.50")
        self.assertEqual(self.client.get(f"/internal/jobs/{uuid.uuid4()}", **HEADERS).status_code, 404)

    def test_cancel_is_idempotent(self):
        body = job_request()
        self.post("/internal/jobs", body)
        first = self.post(f"/internal/jobs/{body['order_ref']}/cancel", {"reason": "Cancelled by the customer"})
        again = self.post(f"/internal/jobs/{body['order_ref']}/cancel", {"reason": "Cancelled by the customer"})
        self.assertEqual((first.status_code, again.status_code), (200, 200))
        job = DeliveryJob.objects.get(order_ref=body["order_ref"])
        self.assertEqual((job.status, job.cancel_reason), (JobStatus.CANCELLED, "Cancelled by the customer"))
        self.assertIsNotNone(job.cancelled_at)

    def test_cancel_is_refused_once_out_for_delivery(self):
        body = job_request()
        self.post("/internal/jobs", body)
        DeliveryJob.objects.filter(order_ref=body["order_ref"]).update(
            status=JobStatus.OUT_FOR_DELIVERY, courier_name="Rami", courier_phone="+961 3 000 000")
        response = self.post(f"/internal/jobs/{body['order_ref']}/cancel", {"reason": "x"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "too_late")
        self.assertEqual(self.post(f"/internal/jobs/{uuid.uuid4()}/cancel", {}).status_code, 404)


class OwnDatabaseOnlyTests(TestCase):
    """LP-94 'Delivery never reads another service's DB'."""

    def test_only_its_own_database_and_role_are_configured(self):
        self.assertEqual(list(settings.DATABASES), ["default"])
        self.assertEqual(settings.DATABASES["default"]["USER"], "lastplate_delivery")
        self.assertIn("lastplate_delivery", connection.settings_dict["NAME"])

    def test_its_tables_are_only_its_own(self):
        tables = set(connection.introspection.table_names())
        app_tables = {name for name in tables if not name.startswith(("auth_", "django_"))}
        self.assertEqual(app_tables, {"delivery_deliveryjob"})

    def test_no_code_imports_another_service(self):
        package = Path(__file__).resolve().parent
        for path in package.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else \
                    [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                for name in names:
                    self.assertFalse(name.split(".")[0] in ("reservations", "marketplace", "accounts", "frontend"),
                                     f"{path.name} imports {name}")
