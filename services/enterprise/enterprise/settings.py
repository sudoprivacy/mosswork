import os
from pathlib import Path
from urllib.parse import urlsplit

BASE_DIR = Path(__file__).resolve().parent.parent
MOSS_LOGIN_URL = os.getenv("MOSS_LOGIN_URL", "").rstrip("/")
LAN_HOST = os.getenv("ENTERPRISE_LAN_HOST", "")
ORIGIN = os.getenv("ENTERPRISE_ORIGIN", "").removesuffix("/")
if not ORIGIN:
    from octop.config import enterprise_origin

    ORIGIN = enterprise_origin(
        "", MOSS_LOGIN_URL, os.getenv("MOSSWORK_ENTERPRISE_PUBLIC_PORT", "8780"), LAN_HOST
    )
origin = urlsplit(ORIGIN)
if origin.scheme != "https" and not (
    origin.scheme == "http" and origin.hostname in {"localhost", "127.0.0.1", LAN_HOST}
):
    raise ValueError("ENTERPRISE_ORIGIN requires HTTPS or loopback")
SECRET_KEY = os.environ["ENTERPRISE_SECRET"]
ALLOWED_HOSTS = [origin.hostname, "enterprise", "localhost", "127.0.0.1"]
CSRF_TRUSTED_ORIGINS = [ORIGIN]
INSTALLED_APPS = ["django.contrib.sessions", "django.contrib.staticfiles", "enterprise"]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("POSTGRES_DB", "mosswork"),
        "USER": os.getenv("POSTGRES_USER", "mosswork_app"),
        "PASSWORD": os.environ["POSTGRES_PASSWORD"],
        "HOST": os.getenv("POSTGRES_HOST", "db"),
        "PORT": os.getenv("POSTGRES_PORT", "5432"),
    }
}
ROOT_URLCONF = "enterprise.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {"context_processors": ["enterprise.navigation.navigation"]},
    }
]
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / ".static"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
TIME_ZONE = os.getenv("ENTERPRISE_TIMEZONE", "Asia/Shanghai")
LANGUAGE_CODE = "zh-hans"
SESSION_COOKIE_NAME = "moss_enterprise_session"
CSRF_COOKIE_NAME = "moss_enterprise_csrf"
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = origin.scheme == "https"
SESSION_COOKIE_AGE = 8 * 3600
SECURE_REFERRER_POLICY = "same-origin"
OIDC_ISSUER = os.getenv("OIDC_ISSUER", "").rstrip("/")
OIDC_CLIENT_ID = os.getenv("OIDC_CLIENT_ID", "")
OIDC_CLIENT_SECRET = os.getenv("OIDC_CLIENT_SECRET", "")
MOSS_RUNTIME_URL = os.getenv("MOSS_RUNTIME_URL", "").rstrip("/")
MOSS_RUNTIME_SECRET = os.getenv("MOSS_RUNTIME_SECRET", "")
MOSS_OAUTH_SECRET = os.getenv("MOSS_OAUTH_SECRET", "")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "loggers": {"django.server": {"level": "WARNING"}},
}

MOSS_BACKCHANNEL_URL = os.getenv("MOSS_BACKCHANNEL_URL", MOSS_LOGIN_URL).rstrip("/")

ENTERPRISE_WORKSPACE_ROOT = os.getenv("ENTERPRISE_WORKSPACE_ROOT", str(BASE_DIR / ".workspaces"))
