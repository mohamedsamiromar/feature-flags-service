import os
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv

from config.env import parse_num_proxies

BASE_DIR = Path(__file__).resolve().parent.parent

# Load .env from project root (no-op when vars are already in the environment,
# so CI/CD and Docker --env-file both work without changes)
load_dotenv(BASE_DIR / ".env")

# ---------------------------------------------------------------------------
# Security
# ---------------------------------------------------------------------------

# Raises KeyError at startup if SECRET_KEY is missing — fail fast, never fall
# back to a hard-coded value in any environment.
SECRET_KEY = os.environ["SECRET_KEY"]

DEBUG = os.getenv("DEBUG", "False") == "True"

ALLOWED_HOSTS = [
    h.strip()
    for h in os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
    if h.strip()
]

# ---------------------------------------------------------------------------
# Application definition
# ---------------------------------------------------------------------------

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",

    "rest_framework",
    "rest_framework_simplejwt",
    # Records rotated and logged-out refresh tokens so they stop working.
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",

    "apps.core",
    "apps.accounts",
    "apps.organizations",
    "apps.flags",
    "apps.rules",
    "apps.segments",
    "apps.targeting",
    "apps.evaluation",
    "apps.audit",
    "apps.environment",
    "apps.sdk_keys",
    "apps.sdk",
]

MIDDLEWARE = [
    # CorsMiddleware must come before CommonMiddleware
    "corsheaders.middleware.CorsMiddleware",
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
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ["DB_NAME"],
        "USER": os.environ["DB_USER"],
        "PASSWORD": os.environ["DB_PASSWORD"],
        "HOST": os.getenv("DB_HOST", "db"),
        "PORT": os.getenv("DB_PORT", "5432"),
        # Reuse connections across requests — reduces TCP handshake overhead.
        "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", "60")),
    }
}

# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

AUTH_USER_MODEL = "accounts.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# ---------------------------------------------------------------------------
# Django REST Framework
# ---------------------------------------------------------------------------

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "apps.sdk_keys.authentication.SDKKeyAuthentication",
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": os.getenv("THROTTLE_RATE_ANON", "60/minute"),
        "user": os.getenv("THROTTLE_RATE_USER", "600/minute"),
        # Dedicated scope applied only to the evaluation endpoint
        "evaluation": os.getenv("THROTTLE_RATE_EVALUATION", "1000/minute"),
        # Bulk evaluation resolves every flag in an environment per call,
        # so it gets a tighter budget than the single-flag endpoint.
        "evaluation_bulk": os.getenv("THROTTLE_RATE_EVALUATION_BULK", "120/minute"),
        # Signup is anonymous and each success writes a user, an organization,
        # a membership, a project, and three environments. Tighter than `anon`.
        "registration": os.getenv("THROTTLE_RATE_REGISTRATION", "10/hour"),
        # Config download is polled, not called per user, and a 304 costs
        # almost nothing. A 30s poll is 120/hour, so this leaves generous room
        # for several processes sharing one key.
        "config_download": os.getenv("THROTTLE_RATE_CONFIG_DOWNLOAD", "600/hour"),
        # Impressions are flushed in batches of up to 1,000, so a generous
        # request budget still bounds the row count an SDK can queue.
        "impressions": os.getenv("THROTTLE_RATE_IMPRESSIONS", "600/minute"),
    },
    # Trusted proxy hops in front of the app server; throttles key on the
    # client IP these hops report. Too low and every caller shares the proxy's
    # budget, which is loud. Too high and `X-Forwarded-For` entries the caller
    # wrote become the identity, which is silent. So 0 when unsure.
    "NUM_PROXIES": parse_num_proxies(os.getenv("NUM_PROXIES")),
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.LimitOffsetPagination",
    "PAGE_SIZE": 50,
    "EXCEPTION_HANDLER": "config.exception_handler.api_exception_handler",
}

# ---------------------------------------------------------------------------
# Simple JWT
# ---------------------------------------------------------------------------

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=int(os.getenv("JWT_ACCESS_MINUTES", "60"))),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=int(os.getenv("JWT_REFRESH_DAYS", "7"))),
    "ROTATE_REFRESH_TOKENS": True,
    # Without this, rotation issues a new refresh token but leaves the old one
    # valid for its full lifetime — a leaked token keeps minting access tokens
    # however often the real client refreshes.
    "BLACKLIST_AFTER_ROTATION": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

# ---------------------------------------------------------------------------
# CORS
# ---------------------------------------------------------------------------

CORS_ALLOWED_ORIGINS = [
    o.strip()
    for o in os.getenv("CORS_ALLOWED_ORIGINS", "http://localhost:3000").split(",")
    if o.strip()
]
CORS_ALLOW_CREDENTIALS = True

# ---------------------------------------------------------------------------
# Cache — Redis DB 1 (Celery broker uses DB 0)
# ---------------------------------------------------------------------------

REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379")

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": f"{REDIS_URL}/1",
    }
}

# How long flag config + rules stay cached (seconds)
FLAG_CACHE_TTL = int(os.getenv("FLAG_CACHE_TTL", "300"))

# ---------------------------------------------------------------------------
# Celery
# ---------------------------------------------------------------------------

CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", f"{REDIS_URL}/0")
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", f"{REDIS_URL}/0")
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TIMEZONE = "UTC"

# ---------------------------------------------------------------------------
# Internationalisation
# ---------------------------------------------------------------------------

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# ---------------------------------------------------------------------------
# Static files
# ---------------------------------------------------------------------------

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

API_VERSION = "v1"
