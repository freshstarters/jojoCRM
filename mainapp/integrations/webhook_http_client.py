import json
import socket
import ssl
from urllib.parse import urlparse

from .script_http_client import (
    MAX_HTTP_RESPONSE_BYTES,
    ScriptHttpError,
    _PinnedHttpsConnection,
    _resolve_and_validate_ips,
    is_hostname_private_or_local,
)

DEFAULT_WEBHOOK_TIMEOUT_SECONDS = 3.0
MAX_WEBHOOK_TIMEOUT_SECONDS = 5.0
MAX_WEBHOOK_RESPONSE_BYTES = MAX_HTTP_RESPONSE_BYTES  # 64 KB
ALLOWED_WEBHOOK_METHODS = ('POST', 'PUT', 'PATCH', 'GET', 'DELETE')
_BLOCKED_HEADER_NAMES = frozenset({'host', 'content-length', 'transfer-encoding', 'connection'})


class WebhookRefusedError(Exception):
    """Raised when a webhook target is refused by SSRF or protocol safety policy."""


class WebhookDeliveryError(Exception):
    """Raised when an allowed webhook fails due to timeout, size cap, TLS, or HTTP error."""


def send_safe_webhook(
    url: str,
    *,
    method: str = 'POST',
    payload: dict | list | None = None,
    headers: dict | None = None,
    timeout_seconds: float = DEFAULT_WEBHOOK_TIMEOUT_SECONDS,
    max_bytes: int = MAX_WEBHOOK_RESPONSE_BYTES,
) -> dict:
    """Send an outbound webhook with strict SSRF, timeout, and response-size caps."""
    text = str(url or '').strip()
    if not text:
        raise WebhookRefusedError('Webhook URL is required.')

    try:
        parsed = urlparse(text)
    except ValueError as exc:
        raise WebhookRefusedError('Invalid webhook URL format.') from exc

    hostname = (parsed.hostname or '').strip().lower()
    if not hostname:
        raise WebhookRefusedError('Webhook URL must include a valid hostname.')

    # Always refuse private/loopback/link-local addresses first, regardless of scheme.
    if is_hostname_private_or_local(hostname):
        raise WebhookRefusedError('Private, loopback, and link-local addresses are refused.')

    if parsed.scheme.lower() != 'https':
        raise WebhookRefusedError('Only HTTPS webhook URLs are allowed.')

    if parsed.username or parsed.password:
        raise WebhookRefusedError('Webhook URLs with embedded credentials are not allowed.')

    try:
        port = parsed.port or 443
    except ValueError as exc:
        raise WebhookRefusedError('Invalid port in webhook URL.') from exc

    clean_method = str(method or 'POST').strip().upper()
    if clean_method not in ALLOWED_WEBHOOK_METHODS:
        raise WebhookRefusedError(f'Unsupported webhook HTTP method "{clean_method}".')

    try:
        resolved_ips = _resolve_and_validate_ips(hostname, port)
    except ScriptHttpError as exc:
        msg = str(exc)
        if 'refused' in msg.lower():
            raise WebhookRefusedError(msg) from exc
        raise WebhookDeliveryError(msg) from exc

    capped_timeout = max(0.1, min(float(timeout_seconds), MAX_WEBHOOK_TIMEOUT_SECONDS))
    capped_bytes = max(1024, min(int(max_bytes), MAX_WEBHOOK_RESPONSE_BYTES))
    path = parsed.path or '/'
    request_target = path + (f'?{parsed.query}' if parsed.query else '')

    host_header = hostname if port == 443 else f'{hostname}:{port}'
    req_headers: dict[str, str] = {
        'Host': host_header,
        'User-Agent': 'jojoCRM-Webhook/1.0',
        'Accept': 'application/json, text/plain;q=0.9, */*;q=0.5',
        'Connection': 'close',
    }
    if isinstance(headers, dict):
        for k, v in headers.items():
            clean_k = str(k or '').strip()
            if not clean_k or clean_k.lower() in _BLOCKED_HEADER_NAMES:
                continue
            clean_v = str(v or '').replace('\r', ' ').replace('\n', ' ').strip()
            if clean_v:
                req_headers[clean_k] = clean_v

    body_bytes: bytes | None = None
    if clean_method in ('POST', 'PUT', 'PATCH'):
        body_bytes = json.dumps(payload if payload is not None else {}, default=str).encode('utf-8')
        req_headers.setdefault('Content-Type', 'application/json')

    ssl_ctx = ssl.create_default_context()
    target_ip = resolved_ips[0][1]
    conn = _PinnedHttpsConnection(
        target_ip=target_ip,
        sni_hostname=hostname,
        port=port,
        timeout=capped_timeout,
        context=ssl_ctx,
    )
    try:
        conn.request(clean_method, request_target, body=body_bytes, headers=req_headers)
        resp = conn.getresponse()
        if 300 <= resp.status < 400:
            raise WebhookRefusedError('HTTP redirects are refused for webhooks.')

        chunks: list[bytes] = []
        total_read = 0
        while True:
            chunk = resp.read(8192)
            if not chunk:
                break
            total_read += len(chunk)
            if total_read > capped_bytes:
                raise WebhookDeliveryError(
                    f'Webhook response exceeded {capped_bytes} byte limit.'
                )
            chunks.append(chunk)

        raw_body = b''.join(chunks)
        text_body = raw_body.decode('utf-8', errors='replace')
        if resp.status >= 400:
            raise WebhookDeliveryError(
                f'Webhook returned HTTP {resp.status}: {text_body[:240]}'.strip()
            )
        return {
            'status_code': resp.status,
            'response_bytes': total_read,
            'body_preview': text_body[:500],
        }
    except (WebhookRefusedError, WebhookDeliveryError):
        raise
    except (TimeoutError, socket.timeout) as exc:
        raise WebhookDeliveryError('Webhook request timed out.') from exc
    except ssl.SSLError as exc:
        raise WebhookDeliveryError(f'Webhook TLS verification failed: {exc}') from exc
    except OSError as exc:
        raise WebhookDeliveryError(f'Webhook connection error: {exc}') from exc
    finally:
        try:
            conn.close()
        except Exception:
            pass
