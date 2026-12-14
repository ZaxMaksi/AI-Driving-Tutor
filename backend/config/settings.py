import sys
from datetime import timedelta
from pathlib import Path
from django.core.exceptions import ImproperlyConfigured
from django.core.management.utils import get_random_secret_key
import environ

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Initialize environment variables
env = environ.Env(
    DJANGO_DEBUG=(bool, False),
    DJANGO_ALLOWED_HOSTS=(list, ["localhost", "127.0.0.1"]),
    CORS_ALLOWED_ORIGINS=(list, ["http://localhost:5173"]),
    CSRF_TRUSTED_ORIGINS=(list, ["http://localhost:5173", "http://127.0.0.1:5173"]),
)

# Load .env file from project root or backend dir
root_env = BASE_DIR.parent / ".env"
backend_env = BASE_DIR / ".env"
if root_env.exists():
    environ.Env.read_env(root_env)
elif backend_env.exists():
    environ.Env.read_env(backend_env)

IS_TESTING = "test" in sys.argv

# Safe production default: DEBUG is False unless explicitly enabled
DEBUG = env.bool("DJANGO_DEBUG", default=False)

# Secret key must come from environment in production; no insecure hardcoded fallback
_INSECURE_PLACEHOLDERS = {
    "",
    "replace_with_your_secret_key",
    "django-insecure-default-key-change-in-production",
    "changeme",
}
_raw_secret = env("DJANGO_SECRET_KEY", default="").strip()
if _raw_secret in _INSECURE_PLACEHOLDERS:
    if DEBUG or IS_TESTING:
        # Ephemeral per-process key only for local debug/testing when env key is absent
        SECRET_KEY = get_random_secret_key()
    else:
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY must be set to a secure non-empty value when DJANGO_DEBUG=False."
        )
else:
    SECRET_KEY = _raw_secret

ALLOWED_HOSTS = env.list("DJANGO_ALLOWED_HOSTS", default=["localhost", "127.0.0.1"])
if (DEBUG or IS_TESTING) and "testserver" not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append("testserver")


# Application definition

INSTALLED_APPS = [
    # Django core apps
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third-party apps
    "rest_framework",
    "rest_framework_simplejwt",
    "corsheaders",
    "drf_spectacular",
    "django_filters",
    # Local apps
    "users",
    "traffic_rules",
    "questions",
    "testing",
    "progress",
    "ai_tutor",
]

MIDDLEWARE = [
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
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"


# Database
# https://docs.djangoproject.com/en/5.2/ref/settings/#databases

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("DB_NAME", default="driving_tutor"),
        "USER": env("DB_USER", default="driving_tutor_user"),
        "PASSWORD": env("DB_PASSWORD", default="local_dev_password"),
        "HOST": env("DB_HOST", default="localhost"),
        "PORT": env("DB_PORT", default="5433"),
    }
}

# Custom User Model
AUTH_USER_MODEL = "users.User"

# Password validation
# https://docs.djangoproject.com/en/5.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]


# Internationalization
# https://docs.djangoproject.com/en/5.2/topics/i18n/

LANGUAGE_CODE = "uk-ua"

TIME_ZONE = "Europe/Kyiv"

USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/5.2/howto/static-files/

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# Django REST Framework
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": (
        "rest_framework.permissions.IsAuthenticatedOrReadOnly",
    ),
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_FILTER_BACKENDS": (
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ),
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 20,
    "DEFAULT_THROTTLE_RATES": {
        "anon": env("DRF_THROTTLE_ANON", default="60/min"),
        "user": env("DRF_THROTTLE_USER", default="120/min"),
        "ai_consult": env("AI_RATE_LIMIT_CONSULT", default="15/min"),
        "ai_explain": env("AI_RATE_LIMIT_EXPLAIN", default="20/min"),
        "ai_generate": env("AI_RATE_LIMIT_GENERATE", default="5/min"),
    },
}

# drf-spectacular (OpenAPI 3 / Swagger)
SPECTACULAR_SETTINGS = {
    "TITLE": "AI Driving Tutor API",
    "DESCRIPTION": "REST API для підготовки до іспиту ПДР України з інтеграцією Gemini AI Tutor",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "ENUM_NAME_OVERRIDES": {
        "AILogStatusEnum": "ai_tutor.models.AIGenerationLog.Status",
        "TestSessionStatusEnum": "testing.models.TestSession.Status",
    },
}

# Simple JWT
SIGNING_KEY = SECRET_KEY if len(SECRET_KEY) >= 32 else (SECRET_KEY * 2)[:64]
SIMPLE_JWT = {
    "SIGNING_KEY": SIGNING_KEY,
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=60),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": False,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

# CORS & CSRF settings
CORS_ALLOWED_ORIGINS = env.list(
    "CORS_ALLOWED_ORIGINS",
    default=["http://localhost:5173", "http://127.0.0.1:5173"],
)
CSRF_TRUSTED_ORIGINS = env.list(
    "CSRF_TRUSTED_ORIGINS",
    default=["http://localhost:5173", "http://127.0.0.1:5173"],
)
CORS_ALLOW_CREDENTIALS = True

# Production HTTP security hardening
if not DEBUG and not IS_TESTING:
    SECURE_CONTENT_TYPE_NOSNIFF = True
    X_FRAME_OPTIONS = "DENY"
    SESSION_COOKIE_HTTPONLY = True
    CSRF_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SECURE = env.bool("DJANGO_SESSION_COOKIE_SECURE", default=True)
    CSRF_COOKIE_SECURE = env.bool("DJANGO_CSRF_COOKIE_SECURE", default=True)
    SECURE_SSL_REDIRECT = env.bool("DJANGO_SECURE_SSL_REDIRECT", default=False)
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Google Gemini API & RAG settings
AI_PROVIDER_MODE = env("AI_PROVIDER_MODE", default="auto")  # auto | gemini | mock
GEMINI_API_KEY = env("GEMINI_API_KEY", default="")
GEMINI_MODEL = env("GEMINI_MODEL", default="gemini-3.5-flash-lite")
GEMINI_FALLBACK_MODELS = env.list(
    "GEMINI_FALLBACK_MODELS",
    default=["gemini-3.5-flash", "gemini-3.6-flash"],
)
GEMINI_EMBEDDING_MODEL = env("GEMINI_EMBEDDING_MODEL", default="gemini-embedding-001")
GEMINI_EMBEDDING_DIM = env.int("GEMINI_EMBEDDING_DIM", default=768)

# AI reliability, timeouts, retries & budget settings
# AI_TIMEOUT_SECONDS задає загальний дедлайн (бюджет часу) на весь користувацький AI-запит
# включно з retrieval/embeddings, основною моделлю, retry, fallback-моделями та додатковими перевірками.
AI_TIMEOUT_SECONDS = env.float("AI_TIMEOUT_SECONDS", default=30.0)
AI_PER_ATTEMPT_TIMEOUT_SECONDS = env.float("AI_PER_ATTEMPT_TIMEOUT_SECONDS", default=0.0) or None
AI_MIN_ATTEMPT_BUDGET_SECONDS = env.float("AI_MIN_ATTEMPT_BUDGET_SECONDS", default=0.2)
AI_EMBEDDING_TIMEOUT_SECONDS = env.float("AI_EMBEDDING_TIMEOUT_SECONDS", default=15.0)
AI_MAX_RETRIES = env.int("AI_MAX_RETRIES", default=2)
AI_EXECUTOR_MAX_WORKERS = env.int("AI_EXECUTOR_MAX_WORKERS", default=16)
AI_EXECUTOR_SLOT_ACQUIRE_TIMEOUT_SECONDS = env.float(
    "AI_EXECUTOR_SLOT_ACQUIRE_TIMEOUT_SECONDS", default=0.5
)
AI_DAILY_TOKEN_BUDGET = env.int("AI_DAILY_TOKEN_BUDGET", default=250000)
AI_MAX_GENERATIONS_PER_DAY = env.int("AI_MAX_GENERATIONS_PER_DAY", default=20)
AI_MAX_QUERY_LENGTH = env.int("AI_MAX_QUERY_LENGTH", default=1000)
AI_DEDUP_WINDOW_SECONDS = env.int("AI_DEDUP_WINDOW_SECONDS", default=15)
AI_INFLIGHT_LEASE_SECONDS = env.float("AI_INFLIGHT_LEASE_SECONDS", default=30.0)
AI_INFLIGHT_GRACE_SECONDS = env.float("AI_INFLIGHT_GRACE_SECONDS", default=5.0)

# RAG retrieval settings
RAG_TOP_K = env.int("RAG_TOP_K", default=6)
RAG_MIN_SIMILARITY = env.float("RAG_MIN_SIMILARITY", default=0.64)
RAG_MAX_CONTEXT_CHARS = env.int("RAG_MAX_CONTEXT_CHARS", default=6000)
