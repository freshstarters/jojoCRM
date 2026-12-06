"""Meta WhatsApp Business Cloud API & Calling webhook client (S6.6)."""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import urllib.error
import urllib.parse
import urllib.request
import uuid

from django.conf import settings

from .storage import MAX_FILE_SIZE_BYTES


class WhatsAppError(Exception):
    """Base exception for Meta WhatsApp Business Cloud API integration errors."""

    status_code = 502

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class WhatsAppNotConfiguredError(WhatsAppError):
    """Raised when required WhatsApp credentials or secrets are missing (fail closed)."""

    status_code = 503


class WhatsAppProviderError(WhatsAppError):
    """Raised when Meta Graph API returns an error or cannot be reached."""

    status_code = 502


class WhatsAppWebhookSignatureError(WhatsAppError):
    """Raised when an incoming Meta webhook signature or verify token fails verification."""

    status_code = 401


def _clean_setting(name: str, default: str = '') -> str:
    return str(getattr(settings, name, default) or default).strip()


def _get_graph_base_url() -> str:
    base = _clean_setting('WHATSAPP_GRAPH_BASE_URL', 'https://graph.facebook.com').rstrip('/')
    version = _clean_setting('WHATSAPP_GRAPH_API_VERSION', 'v21.0').strip('/')
    return f'{base}/{version}'


def _get_timeout() -> float:
    try:
        return max(1.0, float(getattr(settings, 'WHATSAPP_HTTP_TIMEOUT', 15.0) or 15.0))
    except (TypeError, ValueError):
        return 15.0


def _parse_graph_error(raw: str, status_code: int) -> str:
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        parsed = {}
    if isinstance(parsed, dict):
        err = parsed.get('error')
        if isinstance(err, dict):
            msg = err.get('message') or err.get('error_user_msg') or ''
            if isinstance(msg, str) and msg.strip():
                return msg.strip()
        msg = parsed.get('message') or parsed.get('detail') or ''
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    return f'Meta WhatsApp API returned HTTP {status_code}.'


def _graph_json_request(
    method: str,
    url: str,
    *,
    access_token: str,
    payload: dict | None = None,
) -> dict:
    if not access_token:
        raise WhatsAppNotConfiguredError(
            'WhatsApp access token is missing. Connection failed closed.'
        )

    body = json.dumps(payload).encode('utf-8') if payload is not None else None
    headers = {
        'Authorization': f'Bearer {access_token}',
        'Accept': 'application/json',
        'User-Agent': 'jojoCRM/1.0',
    }
    if payload is not None:
        headers['Content-Type'] = 'application/json'

    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=_get_timeout()) as resp:
            raw_body = resp.read().decode('utf-8', errors='replace')
            http_status = getattr(resp, 'status', 200)
    except urllib.error.HTTPError as exc:
        err_raw = exc.read().decode('utf-8', errors='replace')
        raise WhatsAppProviderError(_parse_graph_error(err_raw, exc.code), status_code=502) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise WhatsAppProviderError(
            'Could not reach Meta WhatsApp Cloud API. Please try again.',
            status_code=502,
        ) from exc

    if http_status < 200 or http_status >= 300:
        raise WhatsAppProviderError(_parse_graph_error(raw_body, http_status), status_code=502)

    try:
        parsed = json.loads(raw_body) if raw_body else {}
    except json.JSONDecodeError as exc:
        raise WhatsAppProviderError('Invalid JSON response from Meta WhatsApp Cloud API.') from exc
    return parsed if isinstance(parsed, dict) else {}


def verify_whatsapp_phone_number(*, phone_number_id: str, access_token: str) -> dict:
    """Verify a Meta WhatsApp Business phone_number_id and system-user token against Graph API."""
    clean_id = (phone_number_id or '').strip()
    clean_token = (access_token or '').strip()
    if not clean_id or not clean_token:
        raise WhatsAppNotConfiguredError(
            'WhatsApp Phone Number ID and Access Token are required.'
        )
    query = urllib.parse.urlencode({'fields': 'id,display_phone_number,verified_name'})
    url = f'{_get_graph_base_url()}/{urllib.parse.quote(clean_id, safe="")}?{query}'
    data = _graph_json_request('GET', url, access_token=clean_token)
    return {
        'phone_number_id': str(data.get('id') or clean_id).strip(),
        'display_phone_number': str(data.get('display_phone_number') or '').strip(),
        'verified_name': str(data.get('verified_name') or '').strip(),
    }


def _to_meta_recipient(phone_e164: str) -> str:
    return ''.join(ch for ch in (phone_e164 or '') if ch.isdigit())


def _extract_message_id(parsed: dict) -> str:
    messages = parsed.get('messages')
    if isinstance(messages, list) and messages:
        first = messages[0]
        if isinstance(first, dict):
            return str(first.get('id') or '').strip()
    return ''


def send_whatsapp_text_message(
    *,
    phone_number_id: str,
    access_token: str,
    to_phone: str,
    body: str,
) -> dict:
    """Send a free-form WhatsApp text message via Meta Cloud API."""
    recipient = _to_meta_recipient(to_phone)
    if not recipient:
        raise WhatsAppProviderError('Recipient phone number is invalid for WhatsApp.', status_code=400)

    url = f'{_get_graph_base_url()}/{urllib.parse.quote(phone_number_id, safe="")}/messages'
    payload = {
        'messaging_product': 'whatsapp',
        'recipient_type': 'individual',
        'to': recipient,
        'type': 'text',
        'text': {'preview_url': False, 'body': body},
    }
    parsed = _graph_json_request('POST', url, access_token=access_token, payload=payload)
    return {
        'provider_message_id': _extract_message_id(parsed),
        'raw': parsed,
    }


def send_whatsapp_template_message(
    *,
    phone_number_id: str,
    access_token: str,
    to_phone: str,
    template_name: str,
    language_code: str = 'en_US',
    body_parameters: list[str] | None = None,
) -> dict:
    """Send an approved Meta WhatsApp template message via Meta Cloud API."""
    recipient = _to_meta_recipient(to_phone)
    if not recipient:
        raise WhatsAppProviderError('Recipient phone number is invalid for WhatsApp.', status_code=400)

    template_obj: dict = {
        'name': template_name,
        'language': {'code': language_code or 'en_US'},
    }
    params = [str(item) for item in (body_parameters or []) if str(item).strip()]
    if params:
        template_obj['components'] = [
            {
                'type': 'body',
                'parameters': [{'type': 'text', 'text': item} for item in params],
            }
        ]

    url = f'{_get_graph_base_url()}/{urllib.parse.quote(phone_number_id, safe="")}/messages'
    payload = {
        'messaging_product': 'whatsapp',
        'recipient_type': 'individual',
        'to': recipient,
        'type': 'template',
        'template': template_obj,
    }
    parsed = _graph_json_request('POST', url, access_token=access_token, payload=payload)
    return {
        'provider_message_id': _extract_message_id(parsed),
        'raw': parsed,
    }


def upload_whatsapp_audio_media(
    *,
    phone_number_id: str,
    access_token: str,
    filename: str,
    data: bytes,
    mime_type: str,
) -> str:
    """Upload an audio/* file to Meta WhatsApp Cloud API media endpoint and return its media ID."""
    if not access_token or not phone_number_id:
        raise WhatsAppNotConfiguredError('WhatsApp credentials are not configured.')

    clean_mime = (mime_type or '').split(';')[0].strip().lower()
    if not clean_mime.startswith('audio/'):
        raise WhatsAppProviderError('Only audio/* files can be uploaded to WhatsApp audio.', status_code=400)

    boundary = f'----jojoCRMBoundary{uuid.uuid4().hex}'
    safe_name = (filename or 'voice-note.ogg').replace('"', '').replace('\r', '').replace('\n', '')
    parts = [
        f'--{boundary}\r\n'
        f'Content-Disposition: form-data; name="messaging_product"\r\n\r\n'
        f'whatsapp\r\n'.encode('utf-8'),
        f'--{boundary}\r\n'
        f'Content-Disposition: form-data; name="type"\r\n\r\n'
        f'{clean_mime}\r\n'.encode('utf-8'),
        f'--{boundary}\r\n'
        f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
        f'Content-Type: {clean_mime}\r\n\r\n'.encode('utf-8'),
        data,
        f'\r\n--{boundary}--\r\n'.encode('utf-8'),
    ]
    body = b''.join(parts)

    url = f'{_get_graph_base_url()}/{urllib.parse.quote(phone_number_id, safe="")}/media'
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            'Authorization': f'Bearer {access_token}',
            'Content-Type': f'multipart/form-data; boundary={boundary}',
            'Accept': 'application/json',
            'User-Agent': 'jojoCRM/1.0',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=_get_timeout()) as resp:
            raw_body = resp.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as exc:
        err_raw = exc.read().decode('utf-8', errors='replace')
        raise WhatsAppProviderError(_parse_graph_error(err_raw, exc.code), status_code=502) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise WhatsAppProviderError('Could not upload audio to Meta WhatsApp Cloud API.', status_code=502) from exc

    try:
        parsed = json.loads(raw_body) if raw_body else {}
    except json.JSONDecodeError as exc:
        raise WhatsAppProviderError('Invalid JSON response from Meta media upload.') from exc

    media_id = str(parsed.get('id') or '').strip() if isinstance(parsed, dict) else ''
    if not media_id:
        raise WhatsAppProviderError('Meta media upload did not return a media ID.')
    return media_id


def send_whatsapp_audio_message(
    *,
    phone_number_id: str,
    access_token: str,
    to_phone: str,
    media_id: str,
) -> dict:
    """Send an uploaded audio message via Meta Cloud API."""
    recipient = _to_meta_recipient(to_phone)
    if not recipient:
        raise WhatsAppProviderError('Recipient phone number is invalid for WhatsApp.', status_code=400)

    url = f'{_get_graph_base_url()}/{urllib.parse.quote(phone_number_id, safe="")}/messages'
    payload = {
        'messaging_product': 'whatsapp',
        'recipient_type': 'individual',
        'to': recipient,
        'type': 'audio',
        'audio': {'id': media_id},
    }
    parsed = _graph_json_request('POST', url, access_token=access_token, payload=payload)
    return {
        'provider_message_id': _extract_message_id(parsed),
        'raw': parsed,
    }


def fetch_whatsapp_media_bytes(
    *,
    media_id: str,
    access_token: str,
    fallback_mime_type: str = 'audio/ogg',
) -> tuple[bytes, str, str]:
    """Fetch a WhatsApp audio media binary from Meta Graph API; strictly enforces audio/* MIME type."""
    clean_id = (media_id or '').strip()
    if not clean_id or not access_token:
        raise WhatsAppNotConfiguredError('WhatsApp media ID and access token are required.')

    meta_url = f'{_get_graph_base_url()}/{urllib.parse.quote(clean_id, safe="")}'
    meta = _graph_json_request('GET', meta_url, access_token=access_token)
    download_url = str(meta.get('url') or '').strip()
    if not download_url:
        raise WhatsAppProviderError('Meta did not return a media download URL.')

    mime_type = str(meta.get('mime_type') or fallback_mime_type or 'audio/ogg').split(';')[0].strip().lower()
    if not mime_type.startswith('audio/'):
        raise WhatsAppProviderError(
            f'Refusing to download non-audio WhatsApp media ({mime_type}).',
            status_code=400,
        )

    req = urllib.request.Request(
        download_url,
        headers={
            'Authorization': f'Bearer {access_token}',
            'User-Agent': 'jojoCRM/1.0',
        },
        method='GET',
    )
    try:
        with urllib.request.urlopen(req, timeout=_get_timeout()) as resp:
            header_mime = (resp.headers.get('Content-Type') or '').split(';')[0].strip().lower()
            if header_mime and header_mime != 'application/octet-stream' and not header_mime.startswith('audio/'):
                raise WhatsAppProviderError(
                    f'Refusing non-audio content type from Meta media download ({header_mime}).',
                    status_code=400,
                )
            data = resp.read(MAX_FILE_SIZE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        err_raw = exc.read().decode('utf-8', errors='replace')
        raise WhatsAppProviderError(_parse_graph_error(err_raw, exc.code), status_code=502) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise WhatsAppProviderError('Could not download audio media from Meta.', status_code=502) from exc

    if len(data) > MAX_FILE_SIZE_BYTES:
        raise WhatsAppProviderError('WhatsApp audio exceeds maximum 100 MB storage limit.', status_code=400)

    resolved_mime = mime_type or header_mime or 'audio/ogg'
    ext = mimetypes.guess_extension(resolved_mime) or '.ogg'
    if ext == '.oga':
        ext = '.ogg'
    filename = f'whatsapp-audio-{clean_id[:16]}{ext}'
    return data, resolved_mime, filename


def verify_whatsapp_webhook_signature(
    raw_body: bytes,
    signature_header: str,
    app_secret: str,
) -> None:
    """Verify Meta X-Hub-Signature-256 HMAC-SHA256 digest; fail closed if unconfigured or invalid."""
    secret = (app_secret or '').strip()
    if not secret:
        raise WhatsAppNotConfiguredError(
            'WhatsApp App Secret is not configured. Webhook verification failed closed.'
        )

    provided = (signature_header or '').strip()
    if not provided or not provided.lower().startswith('sha256='):
        raise WhatsAppWebhookSignatureError('Missing or malformed X-Hub-Signature-256 header.')

    provided_hex = provided.split('=', 1)[1].strip().lower()
    expected_hex = hmac.new(
        secret.encode('utf-8'),
        raw_body or b'',
        hashlib.sha256,
    ).hexdigest().lower()

    if not hmac.compare_digest(provided_hex, expected_hex):
        raise WhatsAppWebhookSignatureError('Invalid WhatsApp webhook signature.')
