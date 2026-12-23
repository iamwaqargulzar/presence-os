"""Settings come only from the environment; see .env.example at the repository root."""

import os
from pathlib import Path
from typing import Any

from django.core.exceptions import ImproperlyConfigured

SECRET_KEY = os.environ["PRESENCE_SECRET_KEY"]
DEBUG = os.environ.get("PRESENCE_DEBUG") == "1"
ALLOWED_HOSTS = os.environ.get("PRESENCE_ALLOWED_HOSTS", "127.0.0.1,localhost").split(",")
if DEBUG and set(ALLOWED_HOSTS) - {"127.0.0.1", "localhost"}:
    raise ImproperlyConfigured("PRESENCE_DEBUG may only be enabled for localhost/127.0.0.1")
# TLS ends at Cloudflare; Caddy sets this header on every console request, replacing any value the client sent.
SECURE_PROXY_SSL_HEADER = None if DEBUG else ("HTTP_X_FORWARDED_PROTO", "https")
X_FRAME_OPTIONS = "DENY"

ROOT_URLCONF = "presence_core.urls"
INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "django.contrib.sessions",
    "django.contrib.postgres",
    "django.contrib.humanize",  # allauth's session list template loads it
    "presence_core",
    "presence_core.identity",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    "allauth.usersessions",
]
MIDDLEWARE = [
    "presence_core.observability.RequestIdMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "allauth.usersessions.middleware.UserSessionsMiddleware",
    "presence_core.identity.middleware.ActingContextMiddleware",
]
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {"context_processors": ["django.template.context_processors.request"]},
    }
]
# Two roles (R0-003, docs/security/database-tenancy-rls.md): the runtime role serves requests under
# row-level security and owns nothing; the migration role owns the schema and only runs migrations.
_DB: dict[str, Any] = {
    "ENGINE": "django.db.backends.postgresql",
    "NAME": os.environ.get("PRESENCE_DB_NAME", "presence_dev"),
    "HOST": os.environ.get("PRESENCE_DB_HOST", "127.0.0.1"),
    "PORT": os.environ.get("PRESENCE_DB_PORT", "15432"),
}
# A database on another host must prove its identity; its CA comes from libpq's PGSSLROOTCERT or ~/.postgresql/root.crt.
_REMOTE_DB = _DB["HOST"] not in ("", "127.0.0.1", "localhost", "::1")
_SSLMODE = os.environ.get("PRESENCE_DB_SSLMODE") or ("verify-full" if _REMOTE_DB and not DEBUG else "")
if _SSLMODE:
    _DB["OPTIONS"] = {"sslmode": _SSLMODE}
DATABASES: dict[str, Any] = {
    "default": {
        **_DB,
        "USER": "presence_app",
        "PASSWORD": os.environ.get("PRESENCE_DB_APP_PASSWORD", ""),
        # Reused connections are safe because the tenant setting is transaction-scoped.
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
    },
}
# The owner role exists only for migrate and test jobs: running processes never get its password, and
# presence_core.apps refuses to start a runtime process that has this alias (R0-003 review F1).
if os.environ.get("PRESENCE_DB_MIGRATOR_PASSWORD"):
    DATABASES["migrator"] = {
        **_DB,
        "USER": "presence_migrator",
        "PASSWORD": os.environ["PRESENCE_DB_MIGRATOR_PASSWORD"],
    }
    # Tests reuse the migration role's test database but still connect as presence_app.
    DATABASES["default"]["TEST"] = {"MIRROR": "migrator"}
DATABASE_ROUTERS = ["presence_core.tenancy.MigrateWithMigratorOnly"]

# Identity (R0-004, ADR-0039): Google sign-in by invitation only. There is no password login anywhere.
AUTH_USER_MODEL = "presence_identity.Person"
AUTHENTICATION_BACKENDS = ["presence_core.identity.backends.GoogleOnlyBackend"]
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = not DEBUG
# __Host- stops a sibling subdomain from planting these cookies. It needs Secure, Path=/ and no Domain (Django's
# defaults for the last two), so it cannot be used over plain HTTP in development.
SESSION_COOKIE_NAME = "sessionid" if DEBUG else "__Host-sessionid"
CSRF_COOKIE_NAME = "csrftoken" if DEBUG else "__Host-csrftoken"
SESSION_COOKIE_AGE = 60 * 60 * 12
LOGIN_REDIRECT_URL = "/"
SOCIALACCOUNT_ONLY = True  # removes allauth's signup, password and email-management views
SOCIALACCOUNT_ADAPTER = "presence_core.identity.adapter.InvitationOnlyAdapter"
SOCIALACCOUNT_AUTO_SIGNUP = True
SOCIALACCOUNT_EMAIL_AUTHENTICATION = False  # a person is their Google subject, never their email address
SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT = False
SOCIALACCOUNT_STORE_TOKENS = False
SOCIALACCOUNT_LOGIN_ON_GET = False  # starting a login needs a POST with a CSRF token
ACCOUNT_EMAIL_VERIFICATION = "none"  # Google verifies the address; the adapter requires email_verified
# allauth stores no email address: Person.email is a contact copy set by the adapter, never a login key, so a
# recycled address on a new Google account cannot reach the old person. Email login itself is disabled above.
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_USER_MODEL_EMAIL_FIELD = None
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_UNIQUE_EMAIL = True
ACCOUNT_SIGNUP_FIELDS = ["email"]
SILENCED_SYSTEM_CHECKS = ["account.W001"]  # email is optional at signup because allauth never stores it
SOCIALACCOUNT_PROVIDERS = {
    "google": {
        "APPS": [
            {
                "client_id": os.environ.get("PRESENCE_GOOGLE_CLIENT_ID", ""),
                "secret": os.environ.get("PRESENCE_GOOGLE_CLIENT_SECRET", ""),
            }
        ],
        "SCOPE": ["openid", "email", "profile"],
        "AUTH_PARAMS": {"prompt": "select_account"},
        "OAUTH_PKCE_ENABLED": True,
    }
}

# Fetch Broker: extra blocked ranges (comma-separated CIDRs) beyond the built-in non-public ones, such as the home's
# own public address. Docs: docs/security/fetch-broker.md.
PRESENCE_FETCH_DENY_NETWORKS = os.environ.get("PRESENCE_FETCH_DENY_NETWORKS", "")

# AI gateway adapters (R0-007): key used by ExecutionProfile.adapter -> adapter class. Adding a provider is a new
# file in presence_core/ai/adapters/ plus one line here.
PRESENCE_AI_ADAPTERS = {"fake": "presence_core.ai.adapters.fake.FakeAdapter"}

# Development controller (R0-011, ADR-0040). Runs only on the Worker VM; gate commands come from here, never
# from a worker. Commands are argv lists run without a shell.
PRESENCE_DEVCTL: dict[str, Any] = {
    "repo": os.environ.get("PRESENCE_DEVCTL_REPO", str(Path(__file__).resolve().parents[3])),
    "work_root": os.environ.get("PRESENCE_DEVCTL_WORK_ROOT", "/var/lib/presence-devctl/runs"),
    "harness_commands": {"claude-code-agent-sdk": ["claude"], "prime-agent": ["prime-agent"]},
    "gate_policies": {
        "r0-default": {"revision": 1, "commands": [["make", "check"]], "timeout_seconds": 3600},
    },
}

USE_TZ = True
TIME_ZONE = "UTC"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"json": {"()": "presence_core.observability.JsonFormatter"}},
    "handlers": {"stdout": {"class": "logging.StreamHandler", "formatter": "json"}},
    "root": {"handlers": ["stdout"], "level": os.environ.get("PRESENCE_LOG_LEVEL", "INFO")},
    # presence.request already logs every request with its ID; keep only django.server errors.
    "loggers": {"django.server": {"handlers": ["stdout"], "level": "WARNING", "propagate": False}},
}
