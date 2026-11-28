"""Management command to validate production environment configuration.

Checks that all required environment variables are set and that the
configuration is safe for production deployment. Never prints secrets.
"""

import os
from django.core.management.base import BaseCommand, CommandError
from django.conf import settings


class Command(BaseCommand):
    help = "Validate production environment configuration (secrets never printed)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--strict",
            action="store_true",
            help="Fail on warnings (not just errors).",
        )

    def handle(self, *args, **options):
        strict = options["strict"]
        errors = []
        warnings = []

        def error(msg: str, hint: str = ""):
            errors.append((msg, hint))

        def warn(msg: str, hint: str = ""):
            warnings.append((msg, hint))

        # 1. Required environment variables
        required_vars = [
            "SECRET_KEY",
            "DB_ENGINE",
            "DB_NAME",
            "DB_USER",
            "DB_PASSWORD",
            "DB_HOST",
            "DB_PORT",
            "DB_SSLMODE",
            "ALLOWED_HOSTS",
            "CSRF_TRUSTED_ORIGINS",
        ]
        for var in required_vars:
            val = os.environ.get(var, "").strip()
            if not val:
                error(f"Missing required environment variable: {var}")

        # 2. Database engine must be PostgreSQL
        db_engine = os.environ.get("DB_ENGINE", "").strip()
        if db_engine and "postgresql" not in db_engine:
            error(f"DB_ENGINE must be PostgreSQL, got: {db_engine}")

        db_cfg = settings.DATABASES["default"]
        if "postgresql" not in db_cfg.get("ENGINE", ""):
            error("Django DATABASES['default'] ENGINE is not PostgreSQL")

        # 3. Database host and port
        db_host = db_cfg.get("HOST", "").strip()
        db_port = str(db_cfg.get("PORT", "")).strip()
        if not db_host:
            error("Database host (DB_HOST) is not configured")
        if not db_port.isdigit():
            error(f"Database port (DB_PORT) is not a valid integer: {db_port}")

        # 4. SSL mode must be require
        sslmode = (db_cfg.get("OPTIONS") or {}).get("sslmode", "").strip().lower()
        if sslmode != "require":
            error(f"Database SSL mode must be 'require', got: {sslmode or '<missing>'}")

        # 5. Database connectivity
        try:
            from django.db import connection
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
        except Exception as exc:
            error(f"Database connectivity check failed: {exc}")

        # 6. SECRET_KEY must be set and not the dev default
        secret_key = os.environ.get("SECRET_KEY", "") or os.environ.get("DJANGO_SECRET_KEY", "")
        if not secret_key:
            error("SECRET_KEY (or DJANGO_SECRET_KEY) is not set")
        elif secret_key == "django-insecure-dev-only-set-SECRET_KEY-in-env":
            error("SECRET_KEY is using the insecure development default")

        # 7. DEBUG must be False in production
        if not settings.DEBUG:
            self.stdout.write(self.style.SUCCESS("[PASS] DEBUG=False (production)"))
        else:
            warn("DEBUG=True (should be False in production)")

        # 8. ALLOWED_HOSTS must be configured
        if not settings.ALLOWED_HOSTS or settings.ALLOWED_HOSTS == ["*"]:
            error("ALLOWED_HOSTS is empty or allows all hosts (*)")
        elif "*" in settings.ALLOWED_HOSTS:
            warn("ALLOWED_HOSTS contains wildcard (*)")

        # 9. CSRF_TRUSTED_ORIGINS must be configured
        if not settings.CSRF_TRUSTED_ORIGINS:
            error("CSRF_TRUSTED_ORIGINS is empty")

        # 10. No SQLite configuration in production
        if "sqlite" in db_cfg.get("ENGINE", "").lower():
            error("SQLite database configured in production environment")

        # 11. No local PostgreSQL fallback (host should be Supabase pooler)
        if db_host and db_host in ("localhost", "127.0.0.1", "::1"):
            warn("Database host appears to be local (not Supabase pooler)")

        # 12. SECURE_PROXY_SSL_HEADER should be set for Vercel
        if not getattr(settings, "SECURE_PROXY_SSL_HEADER", None):
            warn("SECURE_PROXY_SSL_HEADER not set (required behind Vercel proxy)")

        # 13. Secure cookies in production
        if not settings.DEBUG:
            if not getattr(settings, "SESSION_COOKIE_SECURE", False):
                warn("SESSION_COOKIE_SECURE is False (should be True in production)")
            if not getattr(settings, "CSRF_COOKIE_SECURE", False):
                warn("CSRF_COOKIE_SECURE is False (should be True in production)")

        # 14. Media storage configuration for production
        if getattr(settings, "IS_PRODUCTION", False):
            if not (getattr(settings, "SUPABASE_URL", "") and getattr(settings, "SUPABASE_SERVICE_ROLE_KEY", "")):
                warn("Supabase Storage not configured (SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY) - media files will be ephemeral on Vercel")

        # Report results
        self.stdout.write("\n=== Environment Validation Report ===\n")

        for msg, hint in errors:
            self.stdout.write(self.style.ERROR(f"[FAIL] {msg}"))
            if hint:
                self.stdout.write(f"       Hint: {hint}")

        for msg, hint in warnings:
            self.stdout.write(self.style.WARNING(f"[WARN] {msg}"))
            if hint:
                self.stdout.write(f"       Hint: {hint}")

        if not errors and not warnings:
            self.stdout.write(self.style.SUCCESS("\nAll checks passed. Environment is production-ready."))
        elif not errors:
            self.stdout.write(self.style.SUCCESS(f"\n{len(warnings)} warning(s), no errors. Environment is functional but review warnings."))
        else:
            self.stdout.write(self.style.ERROR(f"\n{len(errors)} error(s), {len(warnings)} warning(s). Environment NOT ready for production."))

        if strict and warnings:
            raise CommandError("Strict mode: warnings treated as errors")

        if errors:
            raise CommandError("Environment validation failed")

        self.stdout.write("")