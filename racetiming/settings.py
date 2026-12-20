"""Settings for the local race timing web app (single machine on the timing LAN)."""

import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _secret_key() -> str:
    path = BASE_DIR / ".secret_key"
    if not path.exists():
        path.write_text(secrets.token_urlsafe(50))
        path.chmod(0o600)
    return path.read_text().strip()


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY") or _secret_key()
DEBUG = os.environ.get("DJANGO_DEBUG") == "1"
# Served on the timing LAN so the leaderboard can be opened on other screens.
ALLOWED_HOSTS = ["*"]

INSTALLED_APPS = [
    "django.contrib.messages",
    "race",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "racetiming.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.messages.context_processors.messages",
                "race.context_processors.simulation",
            ],
        },
    },
]
WSGI_APPLICATION = "racetiming.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        # RACETIMING_DB=dev.sqlite3 keeps simulated sessions out of the real race data.
        "NAME": BASE_DIR / os.environ.get("RACETIMING_DB", "race.sqlite3"),
        "OPTIONS": {
            # The collector process writes while the web server reads.
            "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;",
            "transaction_mode": "IMMEDIATE",
            "timeout": 20,
        },
    }
}

MESSAGE_STORAGE = "django.contrib.messages.storage.cookie.CookieStorage"
LANGUAGE_CODE = "en-us"
TIME_ZONE = "Europe/Copenhagen"  # CET/CEST, whatever the PC is set to
# 24-hour clock everywhere (Django's English formats would otherwise show "p.m.").
FORMAT_MODULE_PATH = ["racetiming.formats"]
USE_I18N = False
USE_TZ = True
STATIC_URL = "static/"
MEDIA_ROOT = BASE_DIR / "media"  # uploaded files (track logos), served by the app's own views
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

MYLAPS_DECODER_HOST = os.environ.get("MYLAPS_DECODER_HOST", "192.168.1.100")
MYLAPS_DECODER_PORT = int(os.environ.get("MYLAPS_DECODER_PORT", "5403"))
