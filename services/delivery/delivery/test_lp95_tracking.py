"""LP-95: delivery steps (only forward) and the customer's tracking."""

import uuid
from datetime import timedelta

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import TestCase, override_settings
from django.utils import timezone

from .jobs import advance_job
from .models import DeliveryJob, JobStatus
from .test_lp94_jobs import HEADERS, KEY, job_request

_PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE_PEM = _PRIVATE.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()).decode()
PUBLIC_PEM = _PRIVATE.public_key().public_bytes(serialization.Encoding.PEM,
                                                serialization.PublicFormat.SubjectPublicKeyInfo).decode()
COURIER = {"courier_name": "Rami", "courier_phone": "+961 3 123 456"}


def token(user_id=42, role="CUSTOMER"):
    return jwt.encode({"user_id": user_id, "role": role, "token_type": "access",
                       "exp": timezone.now() + timedelta(minutes=15)}, PRIVATE_PEM, algorithm="RS256")


@override_settings(INTERNAL_SERVICE_KEYS={"reservations": [KEY]}, JWT_PUBLIC_KEY=PUBLIC_PEM)
class StepTestCase(TestCase):
    def setUp(self):
        self.body = job_request()
        self.ref = self.body["order_ref"]
        self.client.post("/internal/jobs", self.body, content_type="application/json", **HEADERS)

    def advance(self, step, **extra):
        return self.client.post(f"/internal/jobs/{self.ref}/advance", {"step": step, **extra},
                                content_type="application/json", **HEADERS)

    def job(self):
        return DeliveryJob.objects.get(order_ref=self.ref)


class StepsOnlyForwardTests(StepTestCase):
    def test_the_four_steps_in_order_each_with_its_time(self):
        for step, extra in (("ACCEPTED", {}), ("PREPARING", {}), ("OUT_FOR_DELIVERY", COURIER), ("DELIVERED", {})):
            with self.subTest(step=step):
                self.assertEqual(self.advance(step, **extra).status_code, 200)
        job = self.job()
        self.assertEqual(job.status, JobStatus.DELIVERED)
        times = [job.accepted_at, job.preparing_at, job.out_for_delivery_at, job.delivered_at]
        self.assertTrue(all(times))
        self.assertEqual(times, sorted(times))

    def test_a_step_cannot_be_skipped(self):
        response = self.advance("PREPARING")
        self.assertEqual((response.status_code, response.json()["code"]), (409, "steps_only_forward"))
        self.assertEqual(self.job().status, JobStatus.REQUESTED)

    def test_a_step_never_goes_back(self):
        self.advance("ACCEPTED")
        self.advance("PREPARING")
        response = self.advance("ACCEPTED")
        self.assertEqual((response.status_code, response.json()["code"]), (409, "steps_only_forward"))
        self.assertEqual(self.job().status, JobStatus.PREPARING)

    def test_repeating_the_current_step_answers_the_same(self):
        self.advance("ACCEPTED")
        first = self.job().accepted_at
        self.assertEqual(self.advance("ACCEPTED").status_code, 200)
        self.assertEqual(self.job().accepted_at, first)

    def test_out_for_delivery_needs_the_courier(self):
        self.advance("ACCEPTED")
        self.advance("PREPARING")
        for courier in ({}, {"courier_name": "Rami"}, {"courier_name": "Rami", "courier_phone": "call him"}):
            with self.subTest(courier=courier):
                response = self.advance("OUT_FOR_DELIVERY", **courier)
                self.assertEqual((response.status_code, response.json()["code"]), (400, "courier_required"))
        self.assertEqual(self.advance("OUT_FOR_DELIVERY", **COURIER).json()["courier_name"], "Rami")

    def test_a_cancelled_job_does_not_move(self):
        self.client.post(f"/internal/jobs/{self.ref}/cancel", {}, content_type="application/json", **HEADERS)
        self.assertEqual(self.advance("ACCEPTED").json()["code"], "cancelled")

    def test_unknown_steps_and_jobs_are_refused(self):
        self.assertEqual(self.advance("REQUESTED").status_code, 400)
        self.assertEqual(self.advance("CANCELLED").status_code, 400)
        response = self.client.post(f"/internal/jobs/{uuid.uuid4()}/advance", {"step": "ACCEPTED"},
                                    content_type="application/json", **HEADERS)
        self.assertEqual(response.status_code, 404)

    def test_only_reservations_moves_a_job(self):
        response = self.client.post(f"/internal/jobs/{self.ref}/advance", {"step": "ACCEPTED"},
                                    content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {token()}")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.job().status, JobStatus.REQUESTED)


class CustomerTrackingTests(StepTestCase):
    def track(self, user_id=42, role="CUSTOMER"):
        return self.client.get(f"/api/deliveries/{self.ref}", HTTP_AUTHORIZATION=f"Bearer {token(user_id, role)}")

    def test_the_customer_sees_the_current_step_and_its_time(self):
        self.advance("ACCEPTED")
        body = self.track().json()
        self.assertEqual(body["status"], "ACCEPTED")
        current = [step for step in body["steps"] if step["current"]]
        self.assertEqual([step["step"] for step in current], ["ACCEPTED"])
        self.assertIsNotNone(current[0]["at"])
        self.assertEqual([step["done"] for step in body["steps"]], [True, True, False, False, False])

    def test_the_courier_is_shown_only_once_on_the_way(self):
        self.advance("ACCEPTED")
        self.advance("PREPARING")
        self.assertEqual(self.track().json()["courier_name"], "")
        self.advance("OUT_FOR_DELIVERY", **COURIER)
        body = self.track().json()
        self.assertEqual((body["courier_name"], body["courier_phone"]), ("Rami", "+961 3 123 456"))

    def test_an_estimated_arrival_until_delivered(self):
        self.advance("ACCEPTED")
        self.advance("PREPARING")
        self.advance("OUT_FOR_DELIVERY", **COURIER)
        job = self.job()
        self.assertEqual(self.track().json()["estimated_arrival"],
                         (job.out_for_delivery_at + timedelta(minutes=20)).isoformat())
        self.advance("DELIVERED")
        self.assertIsNone(self.track().json()["estimated_arrival"])

    def test_someone_elses_delivery_is_not_found(self):
        self.assertEqual(self.track(user_id=43).status_code, 404)
        self.assertEqual(self.track(role="SHOP_OPERATOR").status_code, 403)
        self.assertEqual(self.client.get(f"/api/deliveries/{self.ref}").status_code, 401)

    def test_advance_job_directly(self):
        job = advance_job(self.ref, "ACCEPTED")
        self.assertEqual(job.status, JobStatus.ACCEPTED)
