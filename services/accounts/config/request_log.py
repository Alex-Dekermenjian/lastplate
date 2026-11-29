"""LP-91: request IDs and one JSON log line per request.

RequestLogMiddleware (first in MIDDLEWARE):
- takes the request's X-Request-ID if it has a sensible one (letters,
  digits, ".", "_", "-", at most 128 characters), otherwise makes a new one,
  so the same ID follows one click from the website through every service;
- keeps it for this request (current_request_id()), so calls to other
  services send it on (web: frontend/services.py; Reservations:
  marketplace_client.py) and puts it on the response;
- writes one line to the "lastplate.requests" logger when the response is
  ready:
  {"request_id": "...", "service": "web", "method": "GET", "path": "/offers/",
   "status": 200, "duration_ms": 12.3}

Only those six fields are ever written. Never the query string, headers,
cookies or body, so passwords, tokens, session IDs and pickup codes cannot
end up in the log; a path segment that looks like a token is masked too.

The same file is in every service (services share no code).
"""

import contextvars
import json
import logging
import re
import sys
import time
import uuid

from django.conf import settings

HEADER = "X-Request-ID"
_META_KEY = "HTTP_X_REQUEST_ID"
_VALID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
# A long run of token-like characters inside a path (for example a JWT or a
# reset token) is masked; normal IDs and UUIDs are kept.
_TOKENISH = re.compile(r"[A-Za-z0-9_-]{40,}(?:\.[A-Za-z0-9_-]+){0,2}")

logger = logging.getLogger("lastplate.requests")
_current = contextvars.ContextVar("lastplate_request_id", default="")


def current_request_id():
    """The ID of the request being handled, or "" outside a request."""
    return _current.get()


def new_request_id():
    return uuid.uuid4().hex


def accepted_id(value):
    value = (value or "").strip()
    return value if _VALID.match(value) else ""


def safe_path(path):
    return _TOKENISH.sub("[masked]", path or "")[:300]


class RequestLogMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request_id = accepted_id(request.META.get(_META_KEY)) or new_request_id()
        request.request_id = request_id
        token = _current.set(request_id)
        started = time.perf_counter()
        status = 500
        try:
            response = self.get_response(request)
            status = response.status_code
            response[HEADER] = request_id
            return response
        finally:
            logger.info(json.dumps({
                "request_id": request_id,
                "service": getattr(settings, "SERVICE_NAME", "unknown"),
                "method": request.method,
                "path": safe_path(request.path),
                "status": status,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            }, separators=(",", ":")))
            _current.reset(token)


# Pieces each service's LOGGING setting includes.
LOGGING_HANDLERS = {"request_lines": {"class": "logging.StreamHandler", "formatter": "message_only"}}
LOGGING_FORMATTERS = {"message_only": {"format": "%(message)s"}}
# Quiet while the test suite runs (one line per test request would drown the
# output); the LP-91 tests capture the lines themselves.
LOGGING_LOGGERS = {"lastplate.requests": {
    "handlers": ["request_lines"], "level": "WARNING" if "test" in sys.argv else "INFO", "propagate": False}}
