import datetime
import hashlib
import hmac
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from django.conf import settings

MAX_FILE_SIZE_BYTES = 100 * 1024 * 1024  # 100 MB
STORAGE_UNCONFIGURED_MESSAGE = (
    'Cloudflare R2 storage credentials not configured. File storage failed closed.'
)


class StorageConfigurationError(Exception):
    """Raised when required Cloudflare R2 credentials are missing or blank (fail closed)."""

    def __init__(self, message: str = STORAGE_UNCONFIGURED_MESSAGE, *, status_code: int = 503):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class StorageOperationError(Exception):
    """Raised when Cloudflare R2 returns an unexpected transport or HTTP error."""

    def __init__(self, message: str, *, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class R2Config:
    account_id: str
    access_key_id: str
    secret_access_key: str
    bucket_name: str
    endpoint_url: str


def _read_setting_or_env(name: str) -> str:
    val = getattr(settings, name, None)
    if val is None or str(val).strip() == '':
        val = os.environ.get(name, '')
    return str(val or '').strip()


def get_r2_config() -> R2Config:
    """Load and validate Cloudflare R2 credentials, failing closed when unconfigured."""
    account_id = _read_setting_or_env('R2_ACCOUNT_ID')
    access_key_id = _read_setting_or_env('R2_ACCESS_KEY_ID')
    secret_access_key = _read_setting_or_env('R2_SECRET_ACCESS_KEY')
    bucket_name = _read_setting_or_env('R2_BUCKET_NAME')
    endpoint_url = _read_setting_or_env('R2_ENDPOINT_URL')

    if not access_key_id or not secret_access_key or not bucket_name:
        raise StorageConfigurationError(STORAGE_UNCONFIGURED_MESSAGE)
    if not endpoint_url and not account_id:
        raise StorageConfigurationError(STORAGE_UNCONFIGURED_MESSAGE)

    resolved_endpoint = (
        endpoint_url.rstrip('/')
        if endpoint_url
        else f'https://{account_id}.r2.cloudflarestorage.com'
    )
    return R2Config(
        account_id=account_id,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        bucket_name=bucket_name,
        endpoint_url=resolved_endpoint,
    )


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode('utf-8'), hashlib.sha256).digest()


def _get_signature_key(secret_key: str, date_stamp: str, region: str = 'auto', service: str = 's3') -> bytes:
    k_date = _sign(('AWS4' + secret_key).encode('utf-8'), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, service)
    return _sign(k_service, 'aws4_request')


def _s3_request(
    method: str,
    storage_key: str,
    *,
    body: bytes = b'',
    content_type: str | None = None,
    ignore_not_found: bool = False,
) -> tuple[int, bytes, dict[str, str]]:
    cfg = get_r2_config()
    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime('%Y%m%dT%H%M%SZ')
    date_stamp = now.strftime('%Y%m%d')
    region = 'auto'
    service = 's3'

    parsed_endpoint = urllib.parse.urlparse(cfg.endpoint_url)
    host = parsed_endpoint.netloc
    base_path = parsed_endpoint.path.rstrip('/')
    encoded_key = '/'.join(urllib.parse.quote(seg, safe='') for seg in storage_key.lstrip('/').split('/'))
    canonical_uri = f'{base_path}/{cfg.bucket_name}/{encoded_key}'
    if not canonical_uri.startswith('/'):
        canonical_uri = '/' + canonical_uri

    payload_hash = hashlib.sha256(body).hexdigest()
    headers_to_sign = {
        'host': host,
        'x-amz-content-sha256': payload_hash,
        'x-amz-date': amz_date,
    }
    if content_type is not None:
        headers_to_sign['content-type'] = content_type

    sorted_header_keys = sorted(headers_to_sign.keys())
    canonical_headers = ''.join(f'{k}:{headers_to_sign[k]}\n' for k in sorted_header_keys)
    signed_headers = ';'.join(sorted_header_keys)

    canonical_request = '\n'.join(
        [
            method,
            canonical_uri,
            '',
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )

    credential_scope = f'{date_stamp}/{region}/{service}/aws4_request'
    string_to_sign = '\n'.join(
        [
            'AWS4-HMAC-SHA256',
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode('utf-8')).hexdigest(),
        ]
    )
    signing_key = _get_signature_key(cfg.secret_access_key, date_stamp, region, service)
    signature = hmac.new(signing_key, string_to_sign.encode('utf-8'), hashlib.sha256).hexdigest()

    authorization = (
        f'AWS4-HMAC-SHA256 Credential={cfg.access_key_id}/{credential_scope}, '
        f'SignedHeaders={signed_headers}, Signature={signature}'
    )

    url = f'{parsed_endpoint.scheme}://{host}{canonical_uri}'
    req_headers = {
        'Authorization': authorization,
        'x-amz-date': amz_date,
        'x-amz-content-sha256': payload_hash,
    }
    if content_type is not None:
        req_headers['Content-Type'] = content_type

    req = urllib.request.Request(
        url,
        data=body if method in ('PUT', 'POST') else None,
        headers=req_headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(getattr(resp, 'status', 200)), resp.read(), resp_headers
    except urllib.error.HTTPError as exc:
        if ignore_not_found and exc.code == 404:
            return 404, b'', {}
        detail = ''
        try:
            detail = exc.read().decode('utf-8', errors='replace')[:240]
        except Exception:
            detail = str(exc)
        raise StorageOperationError(
            f'Cloudflare R2 {method} failed with HTTP {exc.code}: {detail}',
            status_code=502,
        ) from exc
    except urllib.error.URLError as exc:
        raise StorageOperationError(
            f'Cloudflare R2 {method} connection error: {exc.reason}',
            status_code=502,
        ) from exc


def put_object(storage_key: str, data: bytes, content_type: str = 'application/octet-stream') -> None:
    """Upload bytes to Cloudflare R2 under storage_key."""
    _s3_request('PUT', storage_key, body=data, content_type=content_type or 'application/octet-stream')


def get_object(storage_key: str) -> tuple[bytes, str]:
    """Download bytes and content-type from Cloudflare R2 for storage_key."""
    _, data, headers = _s3_request('GET', storage_key)
    return data, headers.get('content-type', 'application/octet-stream')


def delete_object(storage_key: str, *, ignore_not_found: bool = False) -> None:
    """Delete an object from Cloudflare R2."""
    _s3_request('DELETE', storage_key, ignore_not_found=ignore_not_found)
