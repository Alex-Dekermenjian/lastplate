"""
Django settings for the LastPlate Payment service (LP-96).

Payment simulates a payment provider for the demo: no real provider, no
real money. It owns payments: the order's reservation_ref, the amount and
currency, the card's last 4 digits only, the status (succeeded, declined,
failed, refunded), a transaction id and the times. The full card number and
the CVC are never stored and never logged.

Only Reservations calls it, through /internal/ with its own service key, and
waits for the answer (synchronous). It has no customer API and needs no
sign-in tokens.
"""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
# Values already set in the environment (Docker Compose, CI) take precedence.
load_dotenv(BASE_DIR / ".env", interpolate=False)

SERVICE_NAME = "payment"

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]
# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.environ.get("DJANGO_DEBUG", "False").lower() == "true"

ALLOWED_HOSTS = [
    host.strip()
    for host in os.environ.get("DJANGO_ALLOWED_HOSTS", "127.0.0.1,localhost").split(",")
    if host.strip()
]

# Readiness responses name the connected database only when this is enabled.
HEALTH_EXPOSE_DETAILS = os.environ.get("HEALTH_EXPOSE_DETAILS", "False").lower() == "true"

# Customers, restaurants and couriers have no accounts here. Django's auth
# tables hold only local team admins for this service's own admin.
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "payment",
]
MIDDLEWARE = [
    # LP-91: request ID and one JSON log line per request (first, so it times everything).
    "config.request_log.RequestLogMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# Browsers share cookies across ports on one host, so these names keep an admin
# sign-in here from replacing a session of the web frontend or another admin.
SESSION_COOKIE_NAME = "payment_admin_sessionid"
CSRF_COOKIE_NAME = "payment_admin_csrftoken"
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

WSGI_APPLICATION = "config.wsgi.application"

# JSON-only API. Every endpoint is internal and checks the caller's service key.
REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_AUTHENTICATION_CLASSES": [],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.AllowAny"],
    "UNAUTHENTICATED_USER": None,
}


def _keys(*names):
    return [value for value in (os.environ.get(name, "").strip() for name in names) if value]


# Who may call /internal/: one key per caller, from the environment only
# (compose.env / .env), never Git. A current and a previous key are accepted
# during a changeover.
INTERNAL_SERVICE_KEYS = {
    "reservations": _keys("RESERVATIONS_SERVICE_KEY", "RESERVATIONS_SERVICE_KEY_PREVIOUS"),
}

# Database: this service's own PostgreSQL database and database user.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ["DB_NAME"],
        "USER": os.environ["DB_USER"],
        "PASSWORD": os.environ["DB_PASSWORD"],
        "HOST": os.environ["DB_HOST"],
        "PORT": os.environ["DB_PORT"],
        "OPTIONS": {"connect_timeout": 5},
    }
}

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Beirut"
USE_I18N = True
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Demo clock (development only): with DEMO_CLOCK_FILE set, the site's clock box
# can move "now" for every service. Does nothing when the variable is unset.
from . import demo_clock  # noqa: E402

demo_clock.install()

# LP-91: one JSON line per request (config/request_log.py), tagged with this
# service's name.
from config import request_log as _request_log  # noqa: E402

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {**_request_log.LOGGING_FORMATTERS},
    "handlers": {**_request_log.LOGGING_HANDLERS},
    "loggers": {**_request_log.LOGGING_LOGGERS},
}

TESTING = "test" in sys.argv
