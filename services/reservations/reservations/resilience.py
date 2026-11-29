"""LP-89: circuit breakers and safe retries for calls to other services.

Circuit breaker (one per downstream service, per process):
- CLOSED: calls go through. Each temporary failure (timeout, connection
  error, 5xx) counts; a success resets the count.
- OPEN after CIRCUIT_FAILURE_THRESHOLD failures in a row: calls fail at
  once, without waiting for a timeout, by raising the caller's usual
  "unavailable" exception, so pages show the same friendly message as when
  the service is down.
- HALF_OPEN after CIRCUIT_RESET_SECONDS: one trial call goes through.
  Success closes the breaker; failure opens it again.
Answers such as 400, 403, 404 or 409 are not failures: the service is up.

Retries: only for calls the caller marks safe to repeat, only for
temporary errors that happened fast (connection refused or reset, 502, 503,
504), a few times, with exponential backoff plus random jitter. A timeout
is never retried: it already used the whole time budget, and the first
attempt may still take effect. Calls that are not safe to repeat are never
retried.

The same file is in web/frontend/ and in Reservations: each service keeps
its own copy, as services share no code.
"""

import logging
import random
import threading
import time

from django.conf import settings

logger = logging.getLogger("lastplate.resilience")

CLOSED, OPEN, HALF_OPEN = "CLOSED", "OPEN", "HALF_OPEN"


class CircuitOpen(Exception):
    """The breaker is open: the call was not made."""


class TemporaryError(Exception):
    """A failure worth retrying: it happened fast and changed nothing for sure."""


def _setting(name, default):
    return getattr(settings, name, default)


def enabled():
    return _setting("RESILIENCE_ENABLED", True)


class CircuitBreaker:
    def __init__(self, name):
        self.name = name
        self._lock = threading.Lock()
        self.state = CLOSED
        self.failures = 0
        self.opened_at = 0.0
        self._trial_running = False

    def before_call(self):
        """Raise CircuitOpen if the call must not be made now."""
        with self._lock:
            if self.state == OPEN:
                if time.monotonic() - self.opened_at < _setting("CIRCUIT_RESET_SECONDS", 15):
                    raise CircuitOpen(self.name)
                self.state, self._trial_running = HALF_OPEN, False
            if self.state == HALF_OPEN:
                if self._trial_running:
                    raise CircuitOpen(self.name)
                self._trial_running = True

    def success(self):
        with self._lock:
            if self.state != CLOSED:
                logger.info("Circuit for %s closed again.", self.name)
            self.state, self.failures, self._trial_running = CLOSED, 0, False

    def failure(self):
        with self._lock:
            self.failures += 1
            if self.state == HALF_OPEN or self.failures >= _setting("CIRCUIT_FAILURE_THRESHOLD", 5):
                if self.state != OPEN:
                    logger.warning("Circuit for %s opened after %s failure(s).", self.name, self.failures)
                self.state, self.opened_at, self._trial_running = OPEN, time.monotonic(), False

    def reset(self):
        with self._lock:
            self.state, self.failures, self.opened_at, self._trial_running = CLOSED, 0, 0.0, False


_breakers = {}
_breakers_lock = threading.Lock()


def breaker(name):
    with _breakers_lock:
        return _breakers.setdefault(name, CircuitBreaker(name))


def reset_all():
    with _breakers_lock:
        for item in _breakers.values():
            item.reset()


def backoff_seconds(attempt):
    """Exponential backoff with full jitter: random in [0, base * 2**attempt],
    capped at RETRY_MAX_DELAY_SECONDS."""
    base = _setting("RETRY_BASE_DELAY_SECONDS", 0.1)
    cap = _setting("RETRY_MAX_DELAY_SECONDS", 1.0)
    return random.uniform(0, min(cap, base * (2 ** attempt)))


def call(name, attempt_once, *, safe_to_retry, unavailable):
    """Run attempt_once() through the breaker for `name`.

    attempt_once() returns the answer, or raises TemporaryError (fast,
    retryable) or `unavailable` (any other unknown outcome, e.g. a timeout).
    Raises `unavailable` when the breaker is open or every attempt failed,
    so callers keep handling exactly the exception they handle today.
    """
    if not enabled():
        try:
            return attempt_once()
        except TemporaryError:
            raise unavailable(name) from None

    circuit = breaker(name)
    retries = _setting("RETRY_ATTEMPTS", 2) if safe_to_retry else 0
    for attempt in range(retries + 1):
        try:
            circuit.before_call()
        except CircuitOpen:
            raise unavailable(name) from None
        try:
            answer = attempt_once()
        except TemporaryError:
            circuit.failure()
            if attempt < retries and circuit.state == CLOSED:
                time.sleep(backoff_seconds(attempt))
                continue
            raise unavailable(name) from None
        except unavailable:
            circuit.failure()
            raise
        circuit.success()
        return answer
    raise unavailable(name)
