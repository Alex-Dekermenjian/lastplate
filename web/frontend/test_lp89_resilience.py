"""LP-89: circuit breaker per service and safe retries in web/frontend/services.py.

Done when:
- the breaker opens after N failures and then fails fast (no call made),
  raising the same ServiceUnavailable pages already handle;
- after the cool-down it is half-open: one trial call; success closes it,
  failure opens it again;
- backoff (exponential, with jitter) happens only on temporary errors;
- calls that are not safe to repeat are never retried;
- timeouts are kept and never retried.
"""

import io
from unittest import mock
from urllib.error import HTTPError, URLError

from django.test import SimpleTestCase, override_settings

from . import resilience, services
from .services import ServiceUnavailable

ON = dict(RESILIENCE_ENABLED=True, CIRCUIT_FAILURE_THRESHOLD=3, CIRCUIT_RESET_SECONDS=10,
          RETRY_ATTEMPTS=2, RETRY_BASE_DELAY_SECONDS=0.1, RETRY_MAX_DELAY_SECONDS=1.0)


class FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def ok(body=b'{"results": []}'):
    return FakeResponse(body)


def refused():
    return URLError(ConnectionRefusedError(111, "refused"))


def timed_out():
    return URLError(TimeoutError("timed out"))


def http(code):
    return HTTPError("http://x", code, "error", {}, io.BytesIO(b'{"code": "x"}'))


def get(service="marketplace", path="/api/listings"):
    return services._call(service, "GET", path)


@override_settings(**ON)
class ResilienceTestCase(SimpleTestCase):
    def setUp(self):
        resilience.reset_all()
        self.addCleanup(resilience.reset_all)
        sleep = mock.patch("frontend.resilience.time.sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)
        self.now = 1000.0
        clock = mock.patch("frontend.resilience.time.monotonic", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def urlopen(self, *effects):
        return mock.patch("frontend.services.urlopen", side_effect=list(effects))


class OpensAfterNFailuresTests(ResilienceTestCase):
    def test_three_timeouts_open_it_and_the_fourth_call_is_not_made(self):
        with self.urlopen(timed_out(), timed_out(), timed_out()) as opened:
            for _ in range(3):
                with self.assertRaises(ServiceUnavailable):
                    get()
            self.assertEqual(opened.call_count, 3)
        self.assertEqual(resilience.breaker("marketplace").state, resilience.OPEN)

        with self.urlopen() as opened:
            with self.assertRaises(ServiceUnavailable):  # the same exception pages already handle
                get()
            opened.assert_not_called()  # failed fast, no waiting for a timeout

    def test_each_service_has_its_own_breaker(self):
        with self.urlopen(*[timed_out()] * 3):
            for _ in range(3):
                with self.assertRaises(ServiceUnavailable):
                    get()
        with self.urlopen(ok(b'{"id": 1}')) as opened:
            self.assertEqual(get("accounts", "/api/users/me/"), (200, {"id": 1}))
            opened.assert_called_once()

    def test_answers_like_404_or_409_are_not_failures(self):
        with self.urlopen(http(404), http(409), http(400), http(404)) as opened:
            for expected in (404, 409, 400, 404):
                self.assertEqual(get(path="/api/x")[0], expected)
            self.assertEqual(opened.call_count, 4)
        self.assertEqual(resilience.breaker("marketplace").state, resilience.CLOSED)

    def test_a_success_resets_the_count(self):
        with self.urlopen(timed_out(), timed_out(), ok(), timed_out(), timed_out()):
            for _ in range(2):
                with self.assertRaises(ServiceUnavailable):
                    get()
            get()
            for _ in range(2):
                with self.assertRaises(ServiceUnavailable):
                    get()
        self.assertEqual(resilience.breaker("marketplace").state, resilience.CLOSED)


class HalfOpenTests(ResilienceTestCase):
    def open_it(self):
        with self.urlopen(*[timed_out()] * 3):
            for _ in range(3):
                with self.assertRaises(ServiceUnavailable):
                    get("reservations", "/api/reservations")

    def test_after_the_cool_down_one_trial_call_closes_it_again(self):
        self.open_it()
        self.now += 9.9
        with self.urlopen() as opened:
            with self.assertRaises(ServiceUnavailable):
                get("reservations", "/api/reservations")
            opened.assert_not_called()

        self.now += 0.2
        with self.urlopen(ok(b'{"orders": []}')) as opened:
            self.assertEqual(get("reservations", "/api/reservations"), (200, {"orders": []}))
            opened.assert_called_once()
        self.assertEqual(resilience.breaker("reservations").state, resilience.CLOSED)

    def test_a_failed_trial_opens_it_for_another_cool_down(self):
        self.open_it()
        self.now += 11
        with self.urlopen(timed_out()) as opened:
            with self.assertRaises(ServiceUnavailable):
                get("reservations", "/api/reservations")
            opened.assert_called_once()
        self.assertEqual(resilience.breaker("reservations").state, resilience.OPEN)
        with self.urlopen() as opened:
            with self.assertRaises(ServiceUnavailable):
                get("reservations", "/api/reservations")
            opened.assert_not_called()

    def test_only_one_trial_call_at_a_time(self):
        circuit = resilience.breaker("accounts")
        for _ in range(3):
            circuit.failure()
        self.now += 11
        circuit.before_call()  # the trial
        self.assertEqual(circuit.state, resilience.HALF_OPEN)
        with self.assertRaises(resilience.CircuitOpen):
            circuit.before_call()  # a second caller fails fast meanwhile


class RetryTests(ResilienceTestCase):
    def test_reads_are_retried_with_backoff_on_temporary_errors(self):
        with self.urlopen(refused(), http(503), ok(b'{"n": 1}')) as opened:
            self.assertEqual(get(), (200, {"n": 1}))
            self.assertEqual(opened.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)
        first, second = (call.args[0] for call in self.sleep.call_args_list)
        self.assertTrue(0 <= first <= 0.1 and 0 <= second <= 0.2, (first, second))

    def test_backoff_grows_exponentially_with_jitter_and_a_cap(self):
        for attempt, ceiling in ((0, 0.1), (1, 0.2), (2, 0.4), (3, 0.8), (6, 1.0)):
            values = {resilience.backoff_seconds(attempt) for _ in range(200)}
            self.assertTrue(all(0 <= value <= ceiling for value in values), attempt)
            self.assertGreater(len(values), 50)  # random jitter, not one fixed delay

    def test_timeouts_and_other_errors_are_not_retried(self):
        for error in (timed_out(), http(500), TimeoutError("slow")):
            resilience.reset_all()
            with self.urlopen(error, ok()) as opened:
                with self.assertRaises(ServiceUnavailable):
                    get()
                opened.assert_called_once()
        self.sleep.assert_not_called()

    def test_answers_are_not_retried(self):
        with self.urlopen(http(404)) as opened:
            self.assertEqual(get(path="/api/listings/9")[0], 404)
            opened.assert_called_once()
        self.sleep.assert_not_called()

    def test_giving_up_after_the_retries_raises_the_usual_exception(self):
        with self.urlopen(refused(), refused(), refused(), ok()) as opened:
            with self.assertRaises(ServiceUnavailable):
                get()
            self.assertEqual(opened.call_count, 3)


class UnsafeCallsAreNeverRetriedTests(ResilienceTestCase):
    def test_sign_in_checkout_cancel_and_stock_changes_are_sent_once(self):
        calls = [
            lambda: services.sign_in("a@example.test", "pw"),
            lambda: services.create_reservation("token", "key", [{"listing_id": 1, "quantity": 1}]),
            lambda: services.cancel_order("token", "00000000-0000-0000-0000-000000000000"),
            lambda: services.adjust_stock("token", 1, 1, "more"),
        ]
        for send in calls:
            resilience.reset_all()
            with self.urlopen(refused(), ok()) as opened:
                with self.assertRaises(ServiceUnavailable):
                    send()
                opened.assert_called_once()
        self.sleep.assert_not_called()

    def test_uploads_are_sent_once(self):
        with self.urlopen(http(503), ok()) as opened:
            with self.assertRaises(ServiceUnavailable):
                services._call_multipart("marketplace", "POST", "/api/listings/1/photo", fields={"a": "b"})
            opened.assert_called_once()

    def test_unsafe_failures_still_count_towards_opening(self):
        with self.urlopen(refused(), refused(), refused()):
            for _ in range(3):
                with self.assertRaises(ServiceUnavailable):
                    services.sign_in("a@example.test", "pw")
        self.assertEqual(resilience.breaker("accounts").state, resilience.OPEN)


@override_settings(RESILIENCE_ENABLED=False)
class SwitchedOffTests(SimpleTestCase):
    def test_off_means_one_call_and_the_old_behaviour(self):
        resilience.reset_all()
        with mock.patch("frontend.services.urlopen", side_effect=[refused(), ok()]) as opened:
            with self.assertRaises(ServiceUnavailable):
                get()
            opened.assert_called_once()
