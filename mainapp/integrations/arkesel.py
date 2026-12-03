"""Arkesel SMS API v2 client and webhook signature verifier (S6.3)."""

from __future__ import annotations

import hashlib
import hmac
import json
import urllib.error
import urllib.request

from django.conf import settings


class ArkeselError(Exception):
    """Base exception for Arkesel SMS integration errors."""

    status_code = 502

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class ArkeselNotConfiguredError(ArkeselError):
    """Raised when Arkesel credentials or webhook secrets are missing (fail closed)."""

    status_code = 503


class ArkeselProviderError(ArkeselError):
    """Raised when Arkesel API returns an error or cannot be reached."""

    status_code = 502


class ArkeselWebhookSignatureError(ArkeselError):
    """Raised when an incoming Arkesel webhook signature fails verification."""

    status_code = 401


def _clean_setting(name: str, default: str = '') -> str:
    return (getattr(settings, name, default) or '').strip()


def is_arkesel_configured() -> bool:
    """Return True only when the platform Arkesel API key is configured."""
    return bool(_clean_setting('ARKESEL_API_KEY'))


def is_arkesel_webhook_configured() -> bool:
    """Return True only when the Arkesel webhook signing secret is configured."""
    return bool(_clean_setting('ARKESEL_WEBHOOK_SECRET'))


def _get_timeout() -> float:
    try:
        return max(1.0, float(getattr(settings, 'ARKESEL_HTTP_TIMEOUT', 15.0) or 15.0))
    except (TypeError, ValueError):
        return 15.0


def _extract_provider_message_id(data_field) -> str:
    if isinstance(data_field, dict):
        return str(data_field.get('id') or data_field.get('message_id') or '').strip()
    if isinstance(data_field, list) and data_field:
        first = data_field[0]
        if isinstance(first, dict):
            return str(first.get('id') or first.get('message_id') or '').strip()
        return str(first).strip()
    return ''


def _parse_arkesel_error_body(raw: str, status_code: int) -> str:
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        parsed = {}
    if isinstance(parsed, dict):
        msg = (
            parsed.get('message')
            or parsed.get('error')
            or parsed.get('detail')
            or ''
        )
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    return f'Arkesel SMS API returned HTTP {status_code}.'


def send_arkesel_sms(
    *,
    sender_id: str,
    message: str,
    recipients: list[str],
) -> dict:
    """Dispatch an SMS through jojoCRM's Arkesel SMS v2 account."""
    api_key = _clean_setting('ARKESEL_API_KEY')
    if not api_key:
        raise ArkeselNotConfiguredError(
            'Arkesel SMS API is not configured. Contact the platform administrator.'
        )

    base_url = _clean_setting('ARKESEL_SMS_BASE_URL', 'https://sms.arkesel.com').rstrip('/')
    endpoint = f'{base_url}/api/v2/sms/send'
    payload: dict = {
        'sender': sender_id,
        'message': message,
        'recipients': list(recipients),
    }
    if bool(getattr(settings, 'ARKESEL_SANDBOX', False)):
        payload['sandbox'] = True

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode('utf-8'),
        headers={
            'api-key': api_key,
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': 'jojoCRM/1.0',
        },
        method='POST',
    )

    try:
        with urllib.request.urlopen(req, timeout=_get_timeout()) as resp:
            raw_body = resp.read().decode('utf-8', errors='replace')
            http_status = getattr(resp, 'status', 200)
    except urllib.error.HTTPError as exc:
        err_raw = exc.read().decode('utf-8', errors='replace')
        raise ArkeselProviderError(
            _parse_arkesel_error_body(err_raw, exc.code),
            status_code=502,
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ArkeselProviderError(
            'Could not reach Arkesel SMS gateway. Please try again.'
        ) from exc

    try:
        parsed = json.loads(raw_body) if raw_body else {}
    except json.JSONDecodeError as exc:
        raise ArkeselProviderError('Invalid JSON response from Arkesel SMS gateway.') from exc

    if http_status < 200 or http_status >= 300:
        raise ArkeselProviderError(_parse_arkesel_error_body(raw_body, http_status))

    status_val = str(parsed.get('status') or '').strip().lower()
    if status_val and status_val not in ('success', 'ok'):
        msg = parsed.get('message') or 'Arkesel rejected the SMS send request.'
        raise ArkeselProviderError(str(msg))

    data_field = parsed.get('data')
    return {
        'provider': 'arkesel',
        'provider_message_id': _extract_provider_message_id(data_field),
        'raw': parsed,
    }


def register_arkesel_sender_id(
    *,
    sender_id: str,
    company_name: str = '',
    callback_url: str = '',
) -> dict:
    """Submit a Sender ID to Arkesel's v3 registration endpoint when API key is configured.

    Uses POST {ARKESEL_SMS_BASE_URL}/api/v3/sender-ids/registrations (requires Main API key).
    Never self-approves: returns an optional provider reference for pending review, or falls
    back cleanly to portal-based approval when sub-keys (403) or portal-only regions (422) apply.
    """
    api_key = _clean_setting('ARKESEL_API_KEY')
    if not api_key:
        return {
            'forwarded': False,
            'mode': 'portal_required',
            'provider_ref': '',
        }

    base_url = _clean_setting('ARKESEL_SMS_BASE_URL', 'https://sms.arkesel.com').rstrip('/')
    register_url = (
        _clean_setting('ARKESEL_SENDER_ID_REGISTER_URL')
        or f'{base_url}/api/v3/sender-ids/registrations'
    )

    payload: dict = {'sender_id': sender_id}
    if company_name:
        payload['company_name'] = company_name
    if callback_url:
        payload['callback_url'] = callback_url

    req = urllib.request.Request(
        register_url,
        data=json.dumps(payload).encode('utf-8'),
        headers={
            'api-key': api_key,
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': 'jojoCRM/1.0',
        },
        method='POST',
    )

    try:
        with urllib.request.urlopen(req, timeout=_get_timeout()) as resp:
            raw_body = resp.read().decode('utf-8', errors='replace')
            parsed = json.loads(raw_body) if raw_body else {}
            data_field = parsed.get('data') if isinstance(parsed, dict) else {}
            ref = ''
            if isinstance(data_field, dict):
                ref = str(
                    data_field.get('id')
                    or data_field.get('sender_id')
                    or data_field.get('reference')
                    or ''
                ).strip()
            return {
                'forwarded': True,
                'mode': 'api',
                'provider_ref': ref,
            }
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        # Portal approval or sub-key restriction: stay pending for portal/webhook/admin approval.
        return {
            'forwarded': False,
            'mode': 'portal_required',
            'provider_ref': '',
        }


def verify_arkesel_webhook_signature(raw_body: bytes, signature_header: str) -> None:
    """Verify X-Arkesel-Webhook-Signature HMAC-SHA256 digest; fail closed if unconfigured or invalid."""
    secret = _clean_setting('ARKESEL_WEBHOOK_SECRET')
    if not secret:
        raise ArkeselNotConfiguredError(
            'Arkesel webhook secret is not configured.'
        )

    provided = (signature_header or '').strip()
    if not provided:
        raise ArkeselWebhookSignatureError('Missing Arkesel webhook signature.')

    expected_hex = hmac.new(
        secret.encode('utf-8'),
        raw_body or b'',
        hashlib.sha256,
    ).hexdigest()

    candidates: list[str] = []
    for part in provided.split(','):
        token = part.strip()
        if not token:
            continue
        if '=' in token:
            prefix, value = token.split('=', 1)
            if prefix.strip().lower() in ('v1', 'sha256'):
                candidates.append(value.strip().lower())
        else:
            candidates.append(token.lower())

    if not any(hmac.compare_digest(candidate, expected_hex.lower()) for candidate in candidates):
        raise ArkeselWebhookSignatureError('Invalid Arkesel webhook signature.')
