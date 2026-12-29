"""Paystack GHS payment initialization, verification, and webhook signature verification (S6.3)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings


class PaystackError(Exception):
    """Base exception for Paystack integration errors."""

    status_code = 502

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class PaystackNotConfiguredError(PaystackError):
    """Raised when Paystack API keys or webhook secrets are missing (fail closed)."""

    status_code = 503


class PaystackProviderError(PaystackError):
    """Raised when Paystack returns an error or cannot be reached."""

    status_code = 502


class PaystackWebhookSignatureError(PaystackError):
    """Raised when X-Paystack-Signature fails HMAC-SHA512 verification."""

    status_code = 401


def _clean_setting(name: str, default: str = '') -> str:
    return (getattr(settings, name, default) or '').strip()


def is_paystack_configured() -> bool:
    """Return True only when the platform Paystack secret key is configured."""
    return bool(_clean_setting('PAYSTACK_SECRET_KEY'))


def _get_timeout() -> float:
    try:
        return max(1.0, float(getattr(settings, 'PAYSTACK_HTTP_TIMEOUT', 15.0) or 15.0))
    except (TypeError, ValueError):
        return 15.0


def _paystack_request(method: str, path: str, payload: dict | None = None) -> dict:
    secret_key = _clean_setting('PAYSTACK_SECRET_KEY')
    if not secret_key:
        raise PaystackNotConfiguredError(
            'Paystack payment gateway is not configured. Contact the platform administrator.'
        )

    base_url = _clean_setting('PAYSTACK_BASE_URL', 'https://api.paystack.co').rstrip('/')
    url = f'{base_url}/{path.lstrip("/")}'
    data_bytes = json.dumps(payload).encode('utf-8') if payload is not None else None
    headers = {
        'Authorization': f'Bearer {secret_key}',
        'Accept': 'application/json',
        'User-Agent': 'jojoCRM/1.0',
    }
    if payload is not None:
        headers['Content-Type'] = 'application/json'

    req = urllib.request.Request(
        url,
        data=data_bytes,
        headers=headers,
        method=method.upper(),
    )

    try:
        with urllib.request.urlopen(req, timeout=_get_timeout()) as resp:
            raw_body = resp.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as exc:
        err_raw = exc.read().decode('utf-8', errors='replace')
        msg = f'Paystack returned HTTP {exc.code}.'
        try:
            err_json = json.loads(err_raw) if err_raw else {}
            if isinstance(err_json, dict) and err_json.get('message'):
                msg = str(err_json['message'])
        except json.JSONDecodeError:
            pass
        raise PaystackProviderError(msg, status_code=502) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PaystackProviderError(
            'Could not reach Paystack right now. Please try again.'
        ) from exc

    try:
        parsed = json.loads(raw_body) if raw_body else {}
    except json.JSONDecodeError as exc:
        raise PaystackProviderError('Invalid JSON response from Paystack.') from exc

    if not isinstance(parsed, dict) or not parsed.get('status'):
        msg = parsed.get('message') if isinstance(parsed, dict) else None
        raise PaystackProviderError(str(msg or 'Paystack rejected the request.'))

    return parsed


def initialize_paystack_transaction(
    *,
    email: str,
    amount_pesewas: int,
    reference: str,
    callback_url: str,
    channels: list[str] | None = None,
    metadata: dict | None = None,
) -> dict:
    """Initialize a GHS Paystack hosted checkout transaction for card and mobile money."""
    body: dict = {
        'email': email,
        'amount': int(amount_pesewas),
        'currency': 'GHS',
        'reference': reference,
        'callback_url': callback_url,
        'channels': list(channels or ['card', 'mobile_money']),
    }
    if metadata:
        body['metadata'] = metadata

    parsed = _paystack_request('POST', '/transaction/initialize', body)
    data = parsed.get('data') or {}
    auth_url = str(data.get('authorization_url') or '').strip()
    if not auth_url:
        raise PaystackProviderError('Paystack did not return a checkout authorization URL.')

    return {
        'authorization_url': auth_url,
        'access_code': str(data.get('access_code') or '').strip(),
        'reference': str(data.get('reference') or reference).strip(),
    }


def verify_paystack_transaction(reference: str) -> dict:
    """Verify a Paystack transaction by reference and return its transaction data."""
    quoted = urllib.parse.quote(reference.strip(), safe='')
    parsed = _paystack_request('GET', f'/transaction/verify/{quoted}')
    data = parsed.get('data')
    if not isinstance(data, dict):
        raise PaystackProviderError('Paystack verification response did not include transaction data.')
    return data


def charge_paystack_authorization(
    *,
    authorization_code: str,
    email: str,
    amount_pesewas: int,
    reference: str,
    currency: str = 'GHS',
    metadata: dict | None = None,
) -> dict:
    """Charge a previously authorized Paystack card token once (no automatic retries)."""
    auth_code = (authorization_code or '').strip()
    if not auth_code:
        raise PaystackProviderError('No reusable card authorization code is on file.')

    body: dict = {
        'authorization_code': auth_code,
        'email': email,
        'amount': int(amount_pesewas),
        'currency': (currency or 'GHS').upper(),
        'reference': reference,
    }
    if metadata:
        body['metadata'] = metadata

    parsed = _paystack_request('POST', '/transaction/charge_authorization', body)
    data = parsed.get('data')
    if not isinstance(data, dict):
        raise PaystackProviderError('Paystack charge authorization response did not include data.')
    return data


def refund_paystack_transaction(
    *,
    transaction_reference: str,
    amount_pesewas: int | None = None,
    merchant_note: str = '',
) -> dict:
    """Initiate a Paystack refund (used to reverse day-0 card verification charges)."""
    ref = (transaction_reference or '').strip()
    if not ref:
        raise PaystackProviderError('Transaction reference is required for refund.')

    body: dict = {
        'transaction': ref,
    }
    if amount_pesewas is not None and int(amount_pesewas) > 0:
        body['amount'] = int(amount_pesewas)
    if merchant_note:
        body['merchant_note'] = merchant_note[:255]

    parsed = _paystack_request('POST', '/refund', body)
    data = parsed.get('data')
    if not isinstance(data, dict):
        return {'status': 'pending'}
    return data


def verify_paystack_webhook_signature(
    raw_body: bytes,
    signature_header: str,
    *,
    paystack_v2_signature_header: str = '',
    tolerance_seconds: int = 300,
) -> None:
    """Verify Paystack webhook authenticity; fail closed if unconfigured or invalid.

    Supports both:
    - Modern `Paystack-Signature: t=<unix>,v1=whk_<id>:<hmac_sha512>` signed with `PAYSTACK_WEBHOOK_SECRET` (`whsec_...`).
    - Classic `X-Paystack-Signature: <hmac_sha512>` signed with `PAYSTACK_SECRET_KEY` (`sk_...`).
    """
    webhook_secret = _clean_setting('PAYSTACK_WEBHOOK_SECRET')
    api_secret = _clean_setting('PAYSTACK_SECRET_KEY')
    if not webhook_secret and not api_secret:
        raise PaystackNotConfiguredError('Paystack webhook secret is not configured.')

    # 1. Modern Paystack-Signature header (t=<timestamp>,v1=whk_<id>:<hex>)
    v2_header = (paystack_v2_signature_header or '').strip()
    if v2_header and webhook_secret:
        timestamp_str = ''
        v1_digests: list[str] = []
        for part in v2_header.split(','):
            token = part.strip()
            if not token or '=' not in token:
                continue
            key, val = token.split('=', 1)
            key = key.strip().lower()
            val = val.strip()
            if key == 't':
                timestamp_str = val
            elif key == 'v1':
                digest_hex = val.split(':', 1)[1] if ':' in val else val
                if digest_hex:
                    v1_digests.append(digest_hex.strip().lower())

        if not timestamp_str or not v1_digests:
            raise PaystackWebhookSignatureError('Malformed Paystack-Signature header.')

        try:
            ts_int = int(timestamp_str)
        except ValueError as exc:
            raise PaystackWebhookSignatureError('Invalid Paystack-Signature timestamp.') from exc

        if tolerance_seconds > 0 and abs(int(time.time()) - ts_int) > tolerance_seconds:
            raise PaystackWebhookSignatureError('Expired Paystack-Signature timestamp.')

        signed_payload = timestamp_str.encode('utf-8') + b'.' + (raw_body or b'')
        expected_v2 = hmac.new(
            webhook_secret.encode('utf-8'),
            signed_payload,
            hashlib.sha512,
        ).hexdigest().lower()

        if any(hmac.compare_digest(d, expected_v2) for d in v1_digests):
            return
        raise PaystackWebhookSignatureError('Invalid Paystack-Signature digest.')

    # 2. Classic X-Paystack-Signature header (HMAC-SHA512 of raw body with secret key)
    provided = (signature_header or '').strip().lower()
    if not provided:
        raise PaystackWebhookSignatureError('Missing Paystack webhook signature.')

    candidate_secrets = [s for s in (api_secret, webhook_secret) if s]
    for secret in candidate_secrets:
        expected = hmac.new(
            secret.encode('utf-8'),
            raw_body or b'',
            hashlib.sha512,
        ).hexdigest().lower()
        if hmac.compare_digest(provided, expected):
            return

    raise PaystackWebhookSignatureError('Invalid Paystack webhook signature.')
