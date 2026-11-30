"""
Django settings for the LastPlate web frontend.

The frontend renders pages and calls the service APIs. It owns no domain data.
Its only database holds Django's server-side session rows, so future access
and refresh tokens stay on the server and the browser holds only a random
session ID.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/topics/settings/
"""

import os
import tempfile
from pathlib import Path

from dotenv import load_dotenv

# Build paths inside the frontend like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent
# Values already set in the environment (Docker Compose, CI) take precedence.
load_dotenv(BASE_DIR / ".env", interpolate=False)

SERVICE_NAME = "web"

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]
# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.environ.get("DJANGO_DEBUG", "False").lower() == "true"

def _env_list(name, default=""):
    return [item.strip() for item in os.environ.get(name, default).split(",") if item.strip()]


# LP-46: a Cloudflare quick tunnel (https://<random>.trycloudflare.com) forwards
# to this service so the demo opens on a phone. These are added to whatever the
# environment lists, so localhost keeps working.
TUNNEL_HOST = ".trycloudflare.com"
TUNNEL_ORIGIN = "https://*.trycloudflare.com"

ALLOWED_HOSTS = _env_list("DJANGO_ALLOWED_HOSTS", "127.0.0.1,localhost")
if TUNNEL_HOST not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(TUNNEL_HOST)

CSRF_TRUSTED_ORIGINS = _env_list("DJANGO_CSRF_TRUSTED_ORIGINS")
if TUNNEL_ORIGIN not in CSRF_TRUSTED_ORIGINS:
    CSRF_TRUSTED_ORIGINS.append(TUNNEL_ORIGIN)

# The tunnel ends HTTPS and forwards plain HTTP with X-Forwarded-Proto: https.
# Trusting it lets Django treat those requests as secure (CSRF origin checks,
# redirects). The port is bound to 127.0.0.1, so only the tunnel can set it.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Readiness responses name the connected database only when this is enabled.
HEALTH_EXPOSE_DETAILS = os.environ.get("HEALTH_EXPOSE_DETAILS", "False").lower() == "true"

# Base URLs of the services this frontend calls.
SERVICE_URLS = {
    "accounts": os.environ.get("ACCOUNTS_SERVICE_URL", "http://127.0.0.1:8001"),
    "marketplace": os.environ.get("MARKETPLACE_SERVICE_URL", "http://127.0.0.1:8002"),
    "reservations": os.environ.get("RESERVATIONS_SERVICE_URL", "http://127.0.0.1:8003"),
    # LP-95: the customer's delivery tracking.
    "delivery": os.environ.get("DELIVERY_SERVICE_URL", "http://127.0.0.1:8004"),
}
# The address a visitor's browser uses for Marketplace. Only the staff admin link
# below uses it; photos go through this site's /media/ route instead (LP-46).
MARKETPLACE_PUBLIC_URL = os.environ.get("MARKETPLACE_PUBLIC_URL", "http://127.0.0.1:8002")
# Where LastPlate team members (staff) land after logging in: the Django admin
# where shops are reviewed (LP-9). TODO: our own /console page later.
STAFF_ADMIN_URL = os.environ.get("STAFF_ADMIN_URL", f"{MARKETPLACE_PUBLIC_URL}/admin/")
SERVICE_TIMEOUT_SECONDS = 2  # health checks on the status page
SERVICE_API_TIMEOUT_SECONDS = 8  # API calls; registration hashes a password
CHECKOUT_TIMEOUT_SECONDS = 20  # LP-19: one checkout makes several Marketplace calls


# Application definition
# No auth app: users are authenticated by the Accounts service, not here.

INSTALLED_APPS = [
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "frontend",
]
MIDDLEWARE = [
    # LP-91: request ID and one JSON log line per request (first, so it times everything).
    "config.request_log.RequestLogMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    # LP-50: after a temporary password, nothing opens until a new one is chosen.
    "frontend.middleware.NewPasswordRequiredMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEST_RUNNER = "config.test_runner.NoLiveServicesRunner"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"


# Database: the frontend's own PostgreSQL database, used only for sessions.
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases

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

# Sessions are stored server-side in the database above. Never switch to the
# signed_cookies engine: it would place tokens in the browser cookie.
SESSION_ENGINE = "django.contrib.sessions.backends.db"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = 60 * 60 * 24  # matches the planned refresh-token lifetime
# LP-50: with "Keep me logged in" ticked, the session and Accounts' refresh
# token both last 30 days. Unticked, nothing changes: the session ends when the
# browser closes (and after SESSION_COOKIE_AGE at the latest).
KEEP_LOGGED_IN_SESSION_AGE = 60 * 60 * 24 * 30
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
MESSAGE_STORAGE = "django.contrib.messages.storage.session.SessionStorage"

# LP-37: Images chosen on the last step of a restaurant's request are kept in
# this private folder (never served) until the request is sent, so a mistake on
# that step does not make the owner choose them again.
APPLICATION_UPLOAD_DIR = Path(
    os.environ.get("APPLICATION_UPLOAD_DIR", Path(tempfile.gettempdir()) / "lastplate-applications")
)


# Internationalization
# https://docs.djangoproject.com/en/5.2/topics/i18n/

LANGUAGE_CODE = "en-us"

TIME_ZONE = "Asia/Beirut"

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/5.2/howto/static-files/

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]

# Default primary key field type
# https://docs.djangoproject.com/en/5.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# Demo clock (development only): with DEMO_CLOCK_FILE set, the site's clock box
# can move "now" for every service. Does nothing when the variable is unset.
from . import demo_clock  # noqa: E402

demo_clock.install()


# LP-89: circuit breaker per downstream service and retries for reads
# (frontend/resilience.py). Off while the test suite runs, so existing tests
# see exactly one call per request; the LP-89 tests switch it on.
import sys as _sys  # noqa: E402

RESILIENCE_ENABLED = os.environ.get(
    "RESILIENCE_ENABLED", "False" if "test" in _sys.argv else "True").lower() == "true"
CIRCUIT_FAILURE_THRESHOLD = int(os.environ.get("CIRCUIT_FAILURE_THRESHOLD", "5"))
CIRCUIT_RESET_SECONDS = float(os.environ.get("CIRCUIT_RESET_SECONDS", "15"))
RETRY_ATTEMPTS = int(os.environ.get("RETRY_ATTEMPTS", "2"))
RETRY_BASE_DELAY_SECONDS = float(os.environ.get("RETRY_BASE_DELAY_SECONDS", "0.1"))
RETRY_MAX_DELAY_SECONDS = float(os.environ.get("RETRY_MAX_DELAY_SECONDS", "1.0"))


# LP-91: one JSON line per request (config/request_log.py), tagged with this
# service's name.
SERVICE_NAME = "web"
from config import request_log as _request_log  # noqa: E402

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {**_request_log.LOGGING_FORMATTERS},
    "handlers": {**_request_log.LOGGING_HANDLERS},
    "loggers": {**_request_log.LOGGING_LOGGERS},
}
