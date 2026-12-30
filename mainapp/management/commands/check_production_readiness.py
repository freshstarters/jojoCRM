"""Read-only production readiness audit command for S8.4 hardening."""

from __future__ import annotations

import json
import re

from django.apps import apps
from django.conf import settings
from django.core.cache import cache
from django.core.management.base import BaseCommand
from django.db import connection

FORBIDDEN_CARD_FIELD_RE = re.compile(
    r'(^|_)(card_number|pan|primary_account_number|cvv|cvc|card_pin|track_data)(_|$)',
    re.IGNORECASE,
)


def audit_card_fields_absent() -> dict:
    """Inspect all registered Django models to verify no card PAN/CVV columns exist."""
    flagged: list[str] = []
    for model in apps.get_models():
        for field in model._meta.get_fields():
            name = getattr(field, 'name', '')
            if not name:
                continue
            if FORBIDDEN_CARD_FIELD_RE.search(name):
                flagged.append(f'{model._meta.label}.{name}')
    return {
        'ok': len(flagged) == 0,
        'flagged_fields': flagged,
    }


def _bool_check(value) -> bool:
    return bool(str(value or '').strip())


def build_readiness_report() -> dict:
    db_cfg = settings.DATABASES.get('default', {})
    conn_max_age = db_cfg.get('CONN_MAX_AGE', 0)
    conn_health_checks = bool(db_cfg.get('CONN_HEALTH_CHECKS', False))
    cache_cfg = settings.CACHES.get('default', {})
    cache_backend = str(cache_cfg.get('BACKEND') or '')
    is_redis_cache = 'redis' in cache_backend.lower()

    cache_reachable = False
    cache_error = ''
    try:
        probe_key = 'jojocrm:readiness_probe'
        cache.set(probe_key, 'ok', timeout=5)
        cache_reachable = cache.get(probe_key) == 'ok'
        cache.delete(probe_key)
    except Exception as exc:
        cache_error = str(exc)

    db_reachable = False
    db_error = ''
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            row = cursor.fetchone()
            db_reachable = bool(row and row[0] == 1)
    except Exception as exc:
        db_error = str(exc)

    secret_key = str(getattr(settings, 'SECRET_KEY', '') or '')
    allowed_hosts = list(getattr(settings, 'ALLOWED_HOSTS', ()) or ())
    card_audit = audit_card_fields_absent()

    security = {
        'debug_disabled': not bool(settings.DEBUG),
        'secret_key_strong': bool(
            secret_key
            and not secret_key.startswith('django-insecure-')
            and len(secret_key) >= 32
        ),
        'allowed_hosts_explicit': bool(allowed_hosts and '*' not in allowed_hosts),
        'geo_bypass_disabled': not bool(getattr(settings, 'BYPASS_GEO_CHECK', False)),
        'secure_ssl_redirect': bool(getattr(settings, 'SECURE_SSL_REDIRECT', False)),
        'session_cookie_secure': bool(getattr(settings, 'SESSION_COOKIE_SECURE', False)),
        'csrf_cookie_secure': bool(getattr(settings, 'CSRF_COOKIE_SECURE', False)),
        'hsts_enabled': int(getattr(settings, 'SECURE_HSTS_SECONDS', 0) or 0) > 0,
        'x_frame_options_deny': str(getattr(settings, 'X_FRAME_OPTIONS', '')).upper() == 'DENY',
    }

    infrastructure = {
        'database_reachable': db_reachable,
        'database_error': db_error,
        'conn_max_age': conn_max_age,
        'conn_health_checks': conn_health_checks,
        'cache_backend': cache_backend,
        'cache_is_redis': is_redis_cache,
        'cache_reachable': cache_reachable,
        'cache_error': cache_error,
    }

    integrations = {
        'smtp_email': _bool_check(getattr(settings, 'SERVER_EMAIL', ''))
        and _bool_check(getattr(settings, 'SERVER_EMAIL_PASSWORD', '')),
        'ipinfo_geolocation': _bool_check(getattr(settings, 'IPINFO_TOKEN', '')),
        'google_oauth': _bool_check(getattr(settings, 'GOOGLE_OAUTH_CLIENT_ID', ''))
        and _bool_check(getattr(settings, 'GOOGLE_OAUTH_CLIENT_SECRET', '')),
        'microsoft_oauth': _bool_check(getattr(settings, 'MICROSOFT_OAUTH_CLIENT_ID', ''))
        and _bool_check(getattr(settings, 'MICROSOFT_OAUTH_CLIENT_SECRET', '')),
        'cloudflare_r2': _bool_check(getattr(settings, 'R2_BUCKET_NAME', ''))
        and _bool_check(getattr(settings, 'R2_ACCESS_KEY_ID', ''))
        and _bool_check(getattr(settings, 'R2_SECRET_ACCESS_KEY', '')),
        'arkesel_sms': _bool_check(getattr(settings, 'ARKESEL_API_KEY', ''))
        and _bool_check(getattr(settings, 'SMS_RATE_PER_SEGMENT_GHS', '')),
        'paystack_seat_billing': _bool_check(getattr(settings, 'PAYSTACK_SECRET_KEY', ''))
        and _bool_check(getattr(settings, 'SEAT_PRICE_MONTHLY_GHS', ''))
        and _bool_check(getattr(settings, 'SEAT_PRICE_YEARLY_GHS', '')),
        'meta_whatsapp': _bool_check(getattr(settings, 'WHATSAPP_APP_SECRET', '')),
        'ai_provider': _bool_check(getattr(settings, 'AI_PROVIDER', ''))
        and _bool_check(getattr(settings, 'AI_API_KEY', ''))
        and _bool_check(getattr(settings, 'AI_MODEL', '')),
        'privacy_hosting_countries': _bool_check(getattr(settings, 'DATABASE_HOSTING_COUNTRY', ''))
        and _bool_check(getattr(settings, 'FILE_STORAGE_HOSTING_COUNTRY', '')),
        'dpc_registration_act_843': _bool_check(getattr(settings, 'DPC_REGISTRATION_NUMBER', '')),
    }

    return {
        'security': security,
        'infrastructure': infrastructure,
        'integrations': integrations,
        'card_storage_audit': card_audit,
        'production_ready': bool(
            all(security.values())
            and db_reachable
            and cache_reachable
            and is_redis_cache
            and conn_health_checks
            and card_audit['ok']
        ),
    }


class Command(BaseCommand):
    help = 'Audit production hardening settings, DB pooling, Redis cache, card-field absence, and integration readiness.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--json',
            action='store_true',
            help='Output readiness report as JSON.',
        )

    def handle(self, *args, **options):
        report = build_readiness_report()
        if options.get('json'):
            self.stdout.write(json.dumps(report, indent=2))
            return

        self.stdout.write('jojoCRM Production Readiness Report (S8.4)')
        self.stdout.write('-------------------------------------------')
        self.stdout.write('\n[Security]')
        for key, value in report['security'].items():
            self.stdout.write(f"  {key}: {'OK' if value else 'MISSING'}")

        self.stdout.write('\n[Infrastructure]')
        infra = report['infrastructure']
        self.stdout.write(f"  database_reachable: {'OK' if infra['database_reachable'] else 'FAIL'}")
        self.stdout.write(f"  conn_max_age: {infra['conn_max_age']}")
        self.stdout.write(f"  conn_health_checks: {'OK' if infra['conn_health_checks'] else 'OFF'}")
        self.stdout.write(f"  cache_backend: {infra['cache_backend']}")
        self.stdout.write(f"  cache_reachable: {'OK' if infra['cache_reachable'] else 'FAIL'}")

        self.stdout.write('\n[Integrations]')
        for key, value in report['integrations'].items():
            self.stdout.write(f"  {key}: {'CONFIGURED' if value else 'UNSET'}")

        self.stdout.write('\n[Card Storage Audit]')
        audit = report['card_storage_audit']
        self.stdout.write(
            f"  zero_card_pan_or_cvv_fields: {'OK' if audit['ok'] else 'FAIL ' + str(audit['flagged_fields'])}"
        )

        self.stdout.write(
            f"\nOverall strict production_ready: {'YES' if report['production_ready'] else 'NO'}"
        )
