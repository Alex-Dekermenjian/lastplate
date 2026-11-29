"""LP-89: Reservations' circuit breaker and safe retries for Marketplace calls.

Done when:
- the breaker opens after N failures and fails fast with the usual
  MarketplaceUnavailable / UNKNOWN answers (checkout still says "try again");
- after the cool-down a trial call closes it again, or opens it again;
- backoff only on temporary errors (refused, reset, 502/503/504);
- only safe calls are retried: GETs and the stock calls Marketplace makes
  idempotent by reservation_ref; the demo rewind (a delete) never is;
- timeouts are kept and never retried.
"""

import io
import uuid
from datetime import datetime, timezone
from unittest import mock
from urllib.error import HTTPError, URLError

from django.test import SimpleTestCase, override_settings

from . import marketplace_client as market
from . import resilience

ON = dict(RESILIENCE_ENABLED=True, CIRCUIT_FAILURE_THRESHOLD=3, CIRCUIT_RESET_SECONDS=10,
          RETRY_ATTEMPTS=2, RETRY_BASE_DELAY_SECONDS=0.1, RETRY_MAX_DELAY_SECONDS=1.0,
          MARKETPLACE_SERVICE_KEY="test-only-key-" + "k" * 30, MARKETPLACE_SERVICE_URL="http://marketplace:8000")


class FakeResponse(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def refused():
    return URLError(ConnectionRefusedError(111, "refused"))


def timed_out():
    return URLError(TimeoutError("timed out"))


def http(code):
    return HTTPError("http://x", code, "error", {}, io.BytesIO(b'{"code": "x"}'))


@override_settings(**ON)
class ResilienceTestCase(SimpleTestCase):
    def setUp(self):
        resilience.reset_all()
        self.addCleanup(resilience.reset_all)
        sleep = mock.patch("reservations.resilience.time.sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)
        self.now = 1000.0
        clock = mock.patch("reservations.resilience.time.monotonic", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def urlopen(self, *effects):
        return mock.patch("reservations.marketplace_client.urlopen", side_effect=list(effects))


class OpensAndFailsFastTests(ResilienceTestCase):
    def test_opens_after_n_failures_then_answers_unknown_without_calling(self):
        ref = uuid.uuid4()
        with self.urlopen(timed_out(), timed_out(), timed_out()) as opened:
            for _ in range(3):
                self.assertEqual(market.allocate(ref, 1, 1, 1).kind, market.UNKNOWN)
            self.assertEqual(opened.call_count, 3)
        self.assertEqual(resilience.breaker("marketplace").state, resilience.OPEN)
        with self.urlopen() as opened:
            # The same answers as "Marketplace down", so checkout behaves as today.
            self.assertEqual(market.allocate(ref, 1, 1, 1).kind, market.UNKNOWN)
            self.assertFalse(market.release(ref, 1))
            self.assertEqual(market.stock_call("consume", ref, 1), market.UNKNOWN)
            with self.assertRaises(market.MarketplaceUnavailable):
                market.read_offer(1)
            opened.assert_not_called()

    def test_refusals_like_404_are_not_failures(self):
        with self.urlopen(http(404), http(404), http(404), http(404)):
            for _ in range(4):
                self.assertEqual(market.read_offer(1)[0], 404)
        self.assertEqual(resilience.breaker("marketplace").state, resilience.CLOSED)


class HalfOpenTests(ResilienceTestCase):
    def open_it(self):
        with self.urlopen(*[timed_out()] * 3):
            for _ in range(3):
                with self.assertRaises(market.MarketplaceUnavailable):
                    market.read_offer(1)

    def test_trial_call_after_cool_down_closes_it(self):
        self.open_it()
        self.now += 10.5
        with self.urlopen(FakeResponse(b'{"id": 1}')) as opened:
            self.assertEqual(market.read_offer(1), (200, {"id": 1}))
            opened.assert_called_once()
        self.assertEqual(resilience.breaker("marketplace").state, resilience.CLOSED)

    def test_failed_trial_opens_it_again(self):
        self.open_it()
        self.now += 10.5
        with self.urlopen(timed_out()):
            with self.assertRaises(market.MarketplaceUnavailable):
                market.read_offer(1)
        self.assertEqual(resilience.breaker("marketplace").state, resilience.OPEN)


class RetryTests(ResilienceTestCase):
    def test_idempotent_stock_calls_are_retried_on_temporary_errors(self):
        ref = uuid.uuid4()
        body = ('{"reservation_ref": "%s", "status": "RELEASED"}' % ref).encode()
        with self.urlopen(refused(), http(503), FakeResponse(body)) as opened:
            self.assertTrue(market.release(ref, 1))
            self.assertEqual(opened.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)
        self.assertTrue(all(0 <= call.args[0] <= 0.2 for call in self.sleep.call_args_list))

    def test_reads_are_retried_and_give_up_with_the_usual_exception(self):
        with self.urlopen(refused(), refused(), refused(), FakeResponse(b"{}")) as opened:
            with self.assertRaises(market.MarketplaceUnavailable):
                market.read_offer(1)
            self.assertEqual(opened.call_count, 3)

    def test_timeouts_are_never_retried(self):
        with self.urlopen(timed_out(), FakeResponse(b"{}")) as opened:
            self.assertEqual(market.allocate(uuid.uuid4(), 1, 1, 1).kind, market.UNKNOWN)
            opened.assert_called_once()
        self.sleep.assert_not_called()

    def test_the_demo_rewind_delete_is_never_retried(self):
        with self.urlopen(refused(), FakeResponse(b'{"allocations_removed": 1}')) as opened:
            with self.assertRaises(market.MarketplaceUnavailable):
                market.demo_rewind(datetime.now(timezone.utc), [])
            opened.assert_called_once()
        self.sleep.assert_not_called()


@override_settings(RESILIENCE_ENABLED=False, MARKETPLACE_SERVICE_KEY="k" * 40)
class SwitchedOffTests(SimpleTestCase):
    def test_off_means_one_call(self):
        resilience.reset_all()
        with mock.patch("reservations.marketplace_client.urlopen", side_effect=[refused(), None]) as opened:
            self.assertFalse(market.release(uuid.uuid4(), 1))
            opened.assert_called_once()
