import base64
from datetime import datetime, timedelta, timezone as dt_timezone
from email.header import decode_header
from email.message import EmailMessage
from email.utils import getaddresses, parsedate_to_datetime
import hashlib
import hmac
import html
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone

from ..models import MailboxConnection

MAILBOX_OAUTH_SESSION_KEY = 'mailbox_oauth_pending'
MAILBOX_OAUTH_STATE_TTL_SECONDS = 600

GOOGLE_MAILBOX_SEND_SCOPES = (
    'https://www.googleapis.com/auth/gmail.send '
    'https://www.googleapis.com/auth/userinfo.email'
)
GOOGLE_MAILBOX_TWO_WAY_SCOPES = (
    'https://www.googleapis.com/auth/gmail.send '
    'https://www.googleapis.com/auth/gmail.readonly '
    'https://www.googleapis.com/auth/userinfo.email'
)
GOOGLE_MAILBOX_SCOPES = GOOGLE_MAILBOX_SEND_SCOPES

MICROSOFT_MAILBOX_SEND_SCOPES = (
    'https://graph.microsoft.com/Mail.Send '
    'https://graph.microsoft.com/User.Read '
    'offline_access'
)
MICROSOFT_MAILBOX_TWO_WAY_SCOPES = (
    'https://graph.microsoft.com/Mail.Send '
    'https://graph.microsoft.com/Mail.Read '
    'https://graph.microsoft.com/User.Read '
    'offline_access'
)
MICROSOFT_MAILBOX_SCOPES = MICROSOFT_MAILBOX_SEND_SCOPES

_GRAPH_API_PREFIX = 'https://graph.microsoft.com/'
_HTML_TAG_RE = re.compile(r'<[^>]+>')
_HTML_STYLE_SCRIPT_RE = re.compile(r'<(script|style)[^>]*>.*?</\1>', re.IGNORECASE | re.DOTALL)


class _GmailHistoryExpiredError(Exception):
    """Internal signal that Gmail historyId expired (404) and requires a fresh bounded sync."""


class _MicrosoftDeltaExpiredError(Exception):
    """Internal signal that Microsoft Graph deltaLink expired (410) and requires a fresh sync."""


class MailboxNotConfiguredError(Exception):
    """Raised when mailbox OAuth credentials for a provider are missing."""


class MailboxOAuthError(Exception):
    """Raised when mailbox OAuth authorization or callback validation fails."""


class MailboxReconnectRequiredError(Exception):
    """Raised when a mailbox token was revoked or rejected by the provider."""


class MailboxProviderError(Exception):
    """Raised when the mail provider fails to send or respond."""


def _clean_setting(name: str, default: str = '') -> str:
    return (getattr(settings, name, default) or '').strip()


def normalize_mailbox_mode(mode: str | None) -> str:
    if mode == MailboxConnection.MODE_TWO_WAY:
        return MailboxConnection.MODE_TWO_WAY
    return MailboxConnection.MODE_SEND_ONLY


def get_mailbox_scopes(provider: str, mode: str = MailboxConnection.MODE_SEND_ONLY) -> str:
    normalized_mode = normalize_mailbox_mode(mode)
    if provider == MailboxConnection.PROVIDER_GOOGLE:
        return (
            GOOGLE_MAILBOX_TWO_WAY_SCOPES
            if normalized_mode == MailboxConnection.MODE_TWO_WAY
            else GOOGLE_MAILBOX_SEND_SCOPES
        )
    if provider == MailboxConnection.PROVIDER_MICROSOFT:
        return (
            MICROSOFT_MAILBOX_TWO_WAY_SCOPES
            if normalized_mode == MailboxConnection.MODE_TWO_WAY
            else MICROSOFT_MAILBOX_SEND_SCOPES
        )
    raise ValueError(f'Unsupported mailbox provider: {provider}')


def has_read_scope(provider: str, granted_scopes: str) -> bool:
    tokens = {
        part.strip().lower()
        for part in (granted_scopes or '').replace(',', ' ').split()
        if part.strip()
    }
    if provider == MailboxConnection.PROVIDER_GOOGLE:
        return bool(
            tokens
            & {
                'https://www.googleapis.com/auth/gmail.readonly',
                'gmail.readonly',
                'https://mail.google.com/',
            }
        )
    if provider == MailboxConnection.PROVIDER_MICROSOFT:
        return bool(
            tokens
            & {
                'https://graph.microsoft.com/mail.read',
                'mail.read',
                'https://graph.microsoft.com/mail.readwrite',
                'mail.readwrite',
            }
        )
    return False


def get_mailbox_provider_config(provider: str, mode: str = MailboxConnection.MODE_SEND_ONLY) -> dict:
    normalized_mode = normalize_mailbox_mode(mode)
    if provider == MailboxConnection.PROVIDER_GOOGLE:
        client_id = _clean_setting('GOOGLE_MAILBOX_CLIENT_ID')
        client_secret = _clean_setting('GOOGLE_MAILBOX_CLIENT_SECRET')
        redirect_uri = _clean_setting('GOOGLE_MAILBOX_REDIRECT_URI')
        if not client_id or not client_secret or not redirect_uri:
            raise MailboxNotConfiguredError('Google mailbox connection is not configured.')
        return {
            'provider': provider,
            'label': 'Google',
            'client_id': client_id,
            'client_secret': client_secret,
            'redirect_uri': redirect_uri,
            'scopes': get_mailbox_scopes(provider, normalized_mode),
            'auth_url': 'https://accounts.google.com/o/oauth2/v2/auth',
            'token_url': 'https://oauth2.googleapis.com/token',
            'userinfo_url': 'https://openidconnect.googleapis.com/v1/userinfo',
            'revoke_url': 'https://oauth2.googleapis.com/revoke',
            'send_url': 'https://gmail.googleapis.com/gmail/v1/users/me/messages/send',
            'profile_url': 'https://gmail.googleapis.com/gmail/v1/users/me/profile',
            'messages_url': 'https://gmail.googleapis.com/gmail/v1/users/me/messages',
            'history_url': 'https://gmail.googleapis.com/gmail/v1/users/me/history',
        }

    if provider == MailboxConnection.PROVIDER_MICROSOFT:
        client_id = _clean_setting('MICROSOFT_MAILBOX_CLIENT_ID')
        client_secret = _clean_setting('MICROSOFT_MAILBOX_CLIENT_SECRET')
        tenant_id = _clean_setting('MICROSOFT_MAILBOX_TENANT_ID', 'common') or 'common'
        redirect_uri = _clean_setting('MICROSOFT_MAILBOX_REDIRECT_URI')
        if not client_id or not client_secret or not tenant_id or not redirect_uri:
            raise MailboxNotConfiguredError('Microsoft mailbox connection is not configured.')
        return {
            'provider': provider,
            'label': 'Microsoft',
            'client_id': client_id,
            'client_secret': client_secret,
            'tenant_id': tenant_id,
            'redirect_uri': redirect_uri,
            'scopes': get_mailbox_scopes(provider, normalized_mode),
            'auth_url': f'https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/authorize',
            'token_url': f'https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token',
            'me_url': 'https://graph.microsoft.com/v1.0/me',
            'send_url': 'https://graph.microsoft.com/v1.0/me/sendMail',
            'inbox_delta_url': "https://graph.microsoft.com/v1.0/me/mailFolders('inbox')/messages/delta",
            'sent_delta_url': "https://graph.microsoft.com/v1.0/me/mailFolders('sentitems')/messages/delta",
        }

    raise ValueError(f'Unsupported mailbox provider: {provider}')


def is_mailbox_provider_configured(provider: str) -> bool:
    try:
        get_mailbox_provider_config(provider)
        return True
    except MailboxNotConfiguredError:
        return False


def _pkce_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode('ascii')).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')


def build_mailbox_authorization_url(
    request,
    provider: str,
    user,
    mode: str = MailboxConnection.MODE_SEND_ONLY,
) -> str:
    normalized_mode = normalize_mailbox_mode(mode)
    config = get_mailbox_provider_config(provider, mode=normalized_mode)
    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(48)

    request.session[MAILBOX_OAUTH_SESSION_KEY] = {
        'provider': provider,
        'mode': normalized_mode,
        'state': state,
        'code_verifier': code_verifier,
        'user_id': user.id,
        'workspace_slug': user.workspace.slug,
        'created_at': int(time.time()),
    }

    params = {
        'client_id': config['client_id'],
        'redirect_uri': config['redirect_uri'],
        'response_type': 'code',
        'scope': config['scopes'],
        'state': state,
        'code_challenge': _pkce_challenge(code_verifier),
        'code_challenge_method': 'S256',
    }
    if provider == MailboxConnection.PROVIDER_GOOGLE:
        params['access_type'] = 'offline'
        params['prompt'] = 'consent select_account'
        params['include_granted_scopes'] = 'false'
    elif provider == MailboxConnection.PROVIDER_MICROSOFT:
        params['prompt'] = 'select_account'
        params['response_mode'] = 'query'

    return f"{config['auth_url']}?{urllib.parse.urlencode(params)}"


def _parse_error_payload(raw_bytes: bytes) -> tuple[str, str]:
    try:
        data = json.loads(raw_bytes.decode('utf-8'))
    except Exception:
        return '', ''
    if not isinstance(data, dict):
        return '', ''
    err = data.get('error')
    if isinstance(err, dict):
        code = str(err.get('code') or err.get('status') or '')
        msg = str(err.get('message') or '')
        return code, msg
    return str(err or ''), str(data.get('error_description') or '')


def _http_request(
    url: str,
    *,
    method: str = 'GET',
    data: bytes | None = None,
    headers: dict | None = None,
    timeout: float = 10.0,
) -> tuple[int, bytes, dict]:
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers or {},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, 'status', 200)
            body = resp.read()
            resp_headers = dict(resp.headers.items()) if getattr(resp, 'headers', None) else {}
            return status, body, resp_headers
    except urllib.error.HTTPError as exc:
        body = b''
        try:
            body = exc.read()
        except Exception:
            pass
        return exc.code, body, {}


def _http_post_form(url: str, form_data: dict, timeout: float) -> tuple[int, dict, str, str]:
    encoded = urllib.parse.urlencode(form_data).encode('utf-8')
    try:
        status, body, _headers = _http_request(
            url,
            method='POST',
            data=encoded,
            headers={
                'Accept': 'application/json',
                'Content-Type': 'application/x-www-form-urlencoded',
            },
            timeout=timeout,
        )
    except Exception as exc:
        raise MailboxProviderError(
            'Unable to reach the mail provider.'
        ) from exc

    if status != 200:
        err_code, err_desc = _parse_error_payload(body)
        return status, {}, err_code, err_desc

    try:
        payload = json.loads(body.decode('utf-8'))
    except (ValueError, TypeError) as exc:
        raise MailboxProviderError('Received an invalid token response from the mail provider.') from exc

    if not isinstance(payload, dict):
        raise MailboxProviderError('Received an invalid token response from the mail provider.')
    return status, payload, '', ''


def _fetch_provider_mailbox_profile(provider: str, config: dict, access_token: str, timeout: float) -> tuple[str, str]:
    url = config['userinfo_url'] if provider == MailboxConnection.PROVIDER_GOOGLE else config['me_url']
    try:
        status, body, _headers = _http_request(
            url,
            method='GET',
            headers={
                'Accept': 'application/json',
                'Authorization': f'Bearer {access_token}',
            },
            timeout=timeout,
        )
    except Exception as exc:
        raise MailboxOAuthError('Unable to read mailbox profile from the mail provider.') from exc

    if status != 200:
        raise MailboxOAuthError('Could not verify the connected mailbox address.')

    try:
        profile = json.loads(body.decode('utf-8'))
    except (ValueError, TypeError) as exc:
        raise MailboxOAuthError('Invalid mailbox profile response from the mail provider.') from exc

    if not isinstance(profile, dict):
        raise MailboxOAuthError('Invalid mailbox profile response from the mail provider.')

    if provider == MailboxConnection.PROVIDER_GOOGLE:
        raw_email = (profile.get('email') or '').strip().lower()
        account_id = str(profile.get('sub') or '').strip()
    else:
        raw_email = (profile.get('mail') or profile.get('userPrincipalName') or '').strip().lower()
        account_id = str(profile.get('id') or '').strip()

    try:
        validate_email(raw_email)
    except ValidationError as exc:
        raise MailboxOAuthError('The mail provider did not return a valid email address.') from exc

    return raw_email, account_id


def exchange_mailbox_oauth_callback(request, provider: str, expected_user_id: int) -> dict:
    pending = request.session.pop(MAILBOX_OAUTH_SESSION_KEY, None)
    requested_mode = normalize_mailbox_mode(
        pending.get('mode') if isinstance(pending, dict) else MailboxConnection.MODE_SEND_ONLY
    )
    config = get_mailbox_provider_config(provider, mode=requested_mode)

    provider_error = request.GET.get('error')
    if provider_error:
        raise MailboxOAuthError(f"{config['label']} mailbox connection was cancelled or denied.")

    if not isinstance(pending, dict) or pending.get('provider') != provider:
        raise MailboxOAuthError('Mailbox connection session expired or is invalid. Please try again.')

    if pending.get('user_id') != expected_user_id:
        raise MailboxOAuthError('Mailbox connection session does not match the signed-in user.')

    created_at = pending.get('created_at')
    if not isinstance(created_at, int) or int(time.time()) - created_at > MAILBOX_OAUTH_STATE_TTL_SECONDS:
        raise MailboxOAuthError('Mailbox connection session expired. Please try again.')

    expected_state = pending.get('state')
    returned_state = request.GET.get('state')
    if (
        not isinstance(expected_state, str)
        or not isinstance(returned_state, str)
        or not expected_state
        or not hmac.compare_digest(expected_state, returned_state)
    ):
        raise MailboxOAuthError('Invalid mailbox connection state. Please try again.')

    code = request.GET.get('code')
    if not isinstance(code, str) or not code.strip():
        raise MailboxOAuthError('Authorization code is missing.')

    code_verifier = pending.get('code_verifier')
    if not isinstance(code_verifier, str) or not code_verifier:
        raise MailboxOAuthError('Mailbox connection session is incomplete. Please try again.')

    timeout = float(getattr(settings, 'OAUTH_HTTP_TIMEOUT', 10.0))
    status, token_payload, err_code, _err_desc = _http_post_form(
        config['token_url'],
        {
            'client_id': config['client_id'],
            'client_secret': config['client_secret'],
            'code': code.strip(),
            'code_verifier': code_verifier,
            'grant_type': 'authorization_code',
            'redirect_uri': config['redirect_uri'],
        },
        timeout=timeout,
    )
    if status != 200:
        detail = f' ({err_code})' if err_code else ''
        raise MailboxOAuthError(
            f"Could not complete {config['label']} mailbox authorization{detail}."
        )

    access_token = (token_payload.get('access_token') or '').strip()
    refresh_token = (token_payload.get('refresh_token') or '').strip()
    if not access_token:
        raise MailboxOAuthError(f"{config['label']} did not return an access token.")

    email, account_id = _fetch_provider_mailbox_profile(provider, config, access_token, timeout)
    expires_in = token_payload.get('expires_in')
    try:
        expires_in_int = int(expires_in) if expires_in is not None else 3600
    except (TypeError, ValueError):
        expires_in_int = 3600

    granted_scope = str(token_payload.get('scope') or '')
    if requested_mode == MailboxConnection.MODE_TWO_WAY:
        if not granted_scope or not has_read_scope(provider, granted_scope):
            raise MailboxOAuthError(
                f"{config['label']} did not grant mailbox read permission required for two-way sync."
            )

    return {
        'provider': provider,
        'mode': requested_mode,
        'email': email,
        'provider_account_id': account_id,
        'scope': granted_scope or config['scopes'],
        'access_token': access_token,
        'refresh_token': refresh_token,
        'expires_in': max(60, expires_in_int),
    }


def refresh_mailbox_access_token(
    provider: str,
    refresh_token: str,
    mode: str = MailboxConnection.MODE_SEND_ONLY,
) -> dict:
    config = get_mailbox_provider_config(provider, mode=mode)
    if not refresh_token:
        raise MailboxReconnectRequiredError(
            f"{config['label']} mailbox refresh token is missing. Reconnect your mailbox in Settings."
        )

    form = {
        'client_id': config['client_id'],
        'client_secret': config['client_secret'],
        'refresh_token': refresh_token,
        'grant_type': 'refresh_token',
    }
    if provider == MailboxConnection.PROVIDER_MICROSOFT:
        form['scope'] = config['scopes']

    timeout = float(getattr(settings, 'OAUTH_HTTP_TIMEOUT', 10.0))
    status, token_payload, err_code, _err_desc = _http_post_form(
        config['token_url'],
        form,
        timeout=timeout,
    )
    if status != 200:
        normalized_err = err_code.strip().lower()
        if status in (400, 401) and normalized_err in (
            'invalid_grant',
            'interaction_required',
            'consent_required',
            'login_required',
            'invalid_token',
        ):
            raise MailboxReconnectRequiredError(
                f"Your {config['label']} mailbox access was revoked or expired. Reconnect it in Settings."
            )
        raise MailboxProviderError(
            f"Unable to refresh your {config['label']} mailbox session right now."
        )

    access_token = (token_payload.get('access_token') or '').strip()
    if not access_token:
        raise MailboxProviderError(f"{config['label']} did not return a refreshed access token.")

    new_refresh = (token_payload.get('refresh_token') or '').strip()
    expires_in = token_payload.get('expires_in')
    try:
        expires_in_int = int(expires_in) if expires_in is not None else 3600
    except (TypeError, ValueError):
        expires_in_int = 3600

    return {
        'access_token': access_token,
        'refresh_token': new_refresh or refresh_token,
        'expires_in': max(60, expires_in_int),
    }


def send_mailbox_email(
    *,
    provider: str,
    access_token: str,
    from_email: str,
    to_emails: list[str],
    cc_emails: list[str],
    bcc_emails: list[str],
    subject: str,
    body: str,
) -> str:
    config = get_mailbox_provider_config(provider)
    timeout = float(getattr(settings, 'OAUTH_HTTP_TIMEOUT', 10.0))

    if provider == MailboxConnection.PROVIDER_GOOGLE:
        msg = EmailMessage()
        msg['From'] = from_email
        msg['To'] = ', '.join(to_emails)
        if cc_emails:
            msg['Cc'] = ', '.join(cc_emails)
        if bcc_emails:
            msg['Bcc'] = ', '.join(bcc_emails)
        msg['Subject'] = subject
        msg.set_content(body, subtype='plain', charset='utf-8')
        raw_encoded = base64.urlsafe_b64encode(msg.as_bytes()).decode('ascii')
        payload_bytes = json.dumps({'raw': raw_encoded}).encode('utf-8')
        try:
            status, resp_body, _headers = _http_request(
                config['send_url'],
                method='POST',
                data=payload_bytes,
                headers={
                    'Accept': 'application/json',
                    'Content-Type': 'application/json',
                    'Authorization': f'Bearer {access_token}',
                },
                timeout=timeout,
            )
        except Exception as exc:
            raise MailboxProviderError('Unable to reach Gmail to send the email.') from exc

        if status in (401, 403):
            err_code, _err_desc = _parse_error_payload(resp_body)
            if status == 401 or err_code.lower() in ('unauthenticated', 'insufficientpermissions'):
                raise MailboxReconnectRequiredError(
                    'Your Google mailbox permission expired or was revoked. Reconnect it in Settings.'
                )
        if status not in (200, 201, 202):
            raise MailboxProviderError('Gmail rejected the email send request.')

        try:
            resp_json = json.loads(resp_body.decode('utf-8')) if resp_body else {}
        except (ValueError, TypeError):
            resp_json = {}
        return str(resp_json.get('id') or '')

    if provider == MailboxConnection.PROVIDER_MICROSOFT:
        def _recipients(addrs: list[str]) -> list[dict]:
            return [{'emailAddress': {'address': addr}} for addr in addrs]

        message_payload = {
            'subject': subject,
            'body': {
                'contentType': 'Text',
                'content': body,
            },
            'toRecipients': _recipients(to_emails),
        }
        if cc_emails:
            message_payload['ccRecipients'] = _recipients(cc_emails)
        if bcc_emails:
            message_payload['bccRecipients'] = _recipients(bcc_emails)

        payload_bytes = json.dumps(
            {
                'message': message_payload,
                'saveToSentItems': True,
            }
        ).encode('utf-8')
        try:
            status, resp_body, resp_headers = _http_request(
                config['send_url'],
                method='POST',
                data=payload_bytes,
                headers={
                    'Accept': 'application/json',
                    'Content-Type': 'application/json',
                    'Authorization': f'Bearer {access_token}',
                },
                timeout=timeout,
            )
        except Exception as exc:
            raise MailboxProviderError('Unable to reach Microsoft Graph to send the email.') from exc

        if status in (401, 403):
            err_code, _err_desc = _parse_error_payload(resp_body)
            if status == 401 or err_code.lower() in ('invalidauthenticationtoken', 'erroraccessdenied'):
                raise MailboxReconnectRequiredError(
                    'Your Microsoft mailbox permission expired or was revoked. Reconnect it in Settings.'
                )
        if status not in (200, 202):
            raise MailboxProviderError('Microsoft Graph rejected the email send request.')

        return str(resp_headers.get('request-id') or '')

    raise ValueError(f'Unsupported mailbox provider: {provider}')


def revoke_mailbox_token(provider: str, token: str) -> None:
    """Best-effort token revocation on disconnect or provider replacement."""
    if not token:
        return
    if provider != MailboxConnection.PROVIDER_GOOGLE:
        return
    try:
        config = get_mailbox_provider_config(provider)
        encoded = urllib.parse.urlencode({'token': token}).encode('utf-8')
        _http_request(
            config['revoke_url'],
            method='POST',
            data=encoded,
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            timeout=3.0,
        )
    except Exception:
        pass


def _decode_mime_header_value(raw_value: str) -> str:
    if not raw_value:
        return ''
    parts: list[str] = []
    for chunk, charset in decode_header(raw_value):
        if isinstance(chunk, bytes):
            try:
                parts.append(chunk.decode(charset or 'utf-8', errors='replace'))
            except LookupError:
                parts.append(chunk.decode('utf-8', errors='replace'))
        else:
            parts.append(str(chunk))
    return ''.join(parts).strip()


def _extract_email_addresses(raw_value: str) -> list[str]:
    if not raw_value:
        return []
    result: list[str] = []
    for _name, addr in getaddresses([raw_value]):
        cleaned = (addr or '').strip().lower()
        if not cleaned or cleaned in result:
            continue
        try:
            validate_email(cleaned)
        except ValidationError:
            continue
        result.append(cleaned)
    return result


def _strip_html_to_text(raw_html: str) -> str:
    if not raw_html:
        return ''
    cleaned = _HTML_STYLE_SCRIPT_RE.sub(' ', raw_html)
    cleaned = re.sub(r'<\s*(br|p|div|li|tr)\b[^>]*>', '\n', cleaned, flags=re.IGNORECASE)
    cleaned = _HTML_TAG_RE.sub(' ', cleaned)
    cleaned = html.unescape(cleaned)
    lines = [re.sub(r'[ \t]+', ' ', line).strip() for line in cleaned.splitlines()]
    return '\n'.join(line for line in lines if line).strip()


def _decode_base64url_text(data: str) -> str:
    if not data:
        return ''
    padded = data + '=' * (-len(data) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode('ascii'))
    except Exception:
        return ''
    return raw.decode('utf-8', errors='replace')


def _parse_email_timestamp(raw_date: str, internal_ms: str | int | None = None) -> datetime:
    if raw_date:
        try:
            parsed = parsedate_to_datetime(raw_date)
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=dt_timezone.utc)
                return parsed.astimezone(dt_timezone.utc)
        except (TypeError, ValueError, IndexError):
            pass
    if internal_ms is not None:
        try:
            ms_val = int(internal_ms)
            return datetime.fromtimestamp(ms_val / 1000.0, tz=dt_timezone.utc)
        except (TypeError, ValueError, OSError):
            pass
    return timezone.now()


def _parse_iso_timestamp(raw_value: str | None) -> datetime:
    if raw_value:
        cleaned = raw_value.strip()
        if cleaned.endswith('Z'):
            cleaned = cleaned[:-1] + '+00:00'
        try:
            parsed = datetime.fromisoformat(cleaned)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt_timezone.utc)
            return parsed.astimezone(dt_timezone.utc)
        except ValueError:
            pass
    return timezone.now()


def _extract_gmail_body_and_attachments(payload: dict) -> tuple[str, int]:
    """Walk MIME parts without fetching attachments; return (plain_text, attachment_count)."""
    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachment_count = 0

    def _walk(part: dict) -> None:
        nonlocal attachment_count
        if not isinstance(part, dict):
            return
        mime_type = str(part.get('mimeType') or '').lower()
        filename = str(part.get('filename') or '').strip()
        headers = {
            str(h.get('name') or '').lower(): str(h.get('value') or '')
            for h in (part.get('headers') or [])
            if isinstance(h, dict)
        }
        disposition = headers.get('content-disposition', '').lower()
        body = part.get('body') or {}
        is_attachment = bool(filename) and (
            'attachment' in disposition
            or (bool(body.get('attachmentId')) and 'inline' not in disposition)
        )
        if is_attachment:
            attachment_count += 1
            return

        if mime_type == 'text/plain' and body.get('data'):
            text = _decode_base64url_text(body['data']).strip()
            if text:
                plain_parts.append(text)
        elif mime_type == 'text/html' and body.get('data'):
            text = _strip_html_to_text(_decode_base64url_text(body['data']))
            if text:
                html_parts.append(text)

        for child in part.get('parts') or []:
            _walk(child)

    _walk(payload or {})
    body_text = '\n\n'.join(plain_parts).strip() or '\n\n'.join(html_parts).strip()
    return body_text, attachment_count


def _provider_get_json(
    url: str,
    *,
    provider: str,
    access_token: str,
    timeout: float,
    extra_headers: dict | None = None,
    allow_not_found: bool = False,
    allow_gone: bool = False,
) -> tuple[int, dict]:
    headers = {
        'Accept': 'application/json',
        'Authorization': f'Bearer {access_token}',
    }
    if extra_headers:
        headers.update(extra_headers)
    label = 'Gmail' if provider == MailboxConnection.PROVIDER_GOOGLE else 'Microsoft Graph'
    try:
        status, resp_body, _headers = _http_request(
            url,
            method='GET',
            headers=headers,
            timeout=timeout,
        )
    except Exception as exc:
        raise MailboxProviderError(f'Unable to reach {label} to sync mailbox messages.') from exc

    if allow_not_found and status == 404:
        return status, {}
    if allow_gone and status == 410:
        return status, {}

    if status in (401, 403):
        err_code, err_desc = _parse_error_payload(resp_body)
        lowered_code = err_code.lower()
        lowered_desc = err_desc.lower()
        if (
            status == 401
            or lowered_code
            in (
                'unauthenticated',
                'insufficientpermissions',
                'insufficient_scope',
                'permission_denied',
                'invalidauthenticationtoken',
                'erroraccessdenied',
            )
            or 'insufficient' in lowered_desc
            or 'permission' in lowered_desc
        ):
            provider_name = 'Google' if provider == MailboxConnection.PROVIDER_GOOGLE else 'Microsoft'
            raise MailboxReconnectRequiredError(
                f'Your {provider_name} mailbox read permission expired or was revoked. Reconnect it in Settings.'
            )
        raise MailboxProviderError(f'{label} rejected the mailbox sync request.')

    if status != 200:
        raise MailboxProviderError(f'{label} returned an error while syncing mailbox messages.')

    try:
        payload = json.loads(resp_body.decode('utf-8')) if resp_body else {}
    except (ValueError, TypeError) as exc:
        raise MailboxProviderError(f'Received an invalid sync response from {label}.') from exc

    if not isinstance(payload, dict):
        raise MailboxProviderError(f'Received an invalid sync response from {label}.')
    return status, payload


def _parse_gmail_message(msg_payload: dict, mailbox_email: str) -> dict | None:
    label_ids = set(msg_payload.get('labelIds') or [])
    if 'DRAFT' in label_ids:
        return None

    payload = msg_payload.get('payload') or {}
    headers = {
        str(h.get('name') or '').lower(): str(h.get('value') or '')
        for h in (payload.get('headers') or [])
        if isinstance(h, dict)
    }
    from_list = _extract_email_addresses(headers.get('from', ''))
    from_email = from_list[0] if from_list else ''
    to_emails = _extract_email_addresses(headers.get('to', ''))
    cc_emails = _extract_email_addresses(headers.get('cc', ''))
    bcc_emails = _extract_email_addresses(headers.get('bcc', ''))

    subject = _decode_mime_header_value(headers.get('subject', ''))[:255]
    body_text, attachment_count = _extract_gmail_body_and_attachments(payload)
    if not body_text:
        body_text = html.unescape(str(msg_payload.get('snippet') or '')).strip()

    normalized_mailbox = (mailbox_email or '').strip().lower()
    direction = (
        'outbound'
        if ('SENT' in label_ids or (normalized_mailbox and from_email == normalized_mailbox))
        else 'inbound'
    )
    sent_at = _parse_email_timestamp(headers.get('date', ''), msg_payload.get('internalDate'))

    return {
        'external_message_id': str(msg_payload.get('id') or '').strip(),
        'internet_message_id': str(headers.get('message-id') or '').strip()[:255],
        'subject': subject,
        'from_email': from_email,
        'to_emails': to_emails,
        'cc_emails': cc_emails,
        'bcc_emails': bcc_emails,
        'body': body_text[:20000],
        'direction': direction,
        'sent_at': sent_at,
        'attachment_count': attachment_count,
    }


def fetch_gmail_messages_for_sync(
    *,
    access_token: str,
    sync_cursor: str = '',
    mailbox_email: str = '',
    lookback_days: int = 7,
    max_messages: int = 50,
) -> dict:
    config = get_mailbox_provider_config(
        MailboxConnection.PROVIDER_GOOGLE,
        mode=MailboxConnection.MODE_TWO_WAY,
    )
    timeout = float(getattr(settings, 'OAUTH_HTTP_TIMEOUT', 10.0))
    message_ids: list[str] = []
    seen_ids: set[str] = set()
    next_cursor = (sync_cursor or '').strip()

    if next_cursor:
        page_token = ''
        pages = 0
        history_expired = False
        while pages < 5:
            pages += 1
            query = {
                'startHistoryId': next_cursor,
                'historyTypes': 'messageAdded',
                'maxResults': '100',
            }
            if page_token:
                query['pageToken'] = page_token
            url = f"{config['history_url']}?{urllib.parse.urlencode(query)}"
            status, payload = _provider_get_json(
                url,
                provider=MailboxConnection.PROVIDER_GOOGLE,
                access_token=access_token,
                timeout=timeout,
                allow_not_found=True,
            )
            if status == 404:
                history_expired = True
                break
            if payload.get('historyId'):
                next_cursor = str(payload['historyId'])
            for entry in payload.get('history') or []:
                for added in entry.get('messagesAdded') or []:
                    msg = added.get('message') or {}
                    msg_id = str(msg.get('id') or '').strip()
                    if msg_id and msg_id not in seen_ids:
                        seen_ids.add(msg_id)
                        message_ids.append(msg_id)
            page_token = str(payload.get('nextPageToken') or '').strip()
            if not page_token:
                break
        if history_expired:
            next_cursor = ''
            message_ids = []
            seen_ids = set()

    if not next_cursor:
        _status, profile = _provider_get_json(
            config['profile_url'],
            provider=MailboxConnection.PROVIDER_GOOGLE,
            access_token=access_token,
            timeout=timeout,
        )
        next_cursor = str(profile.get('historyId') or '').strip()
        list_query = urllib.parse.urlencode(
            {
                'q': f'-in:drafts newer_than:{max(1, int(lookback_days))}d',
                'maxResults': str(max(1, min(100, int(max_messages)))),
            }
        )
        _status, list_payload = _provider_get_json(
            f"{config['messages_url']}?{list_query}",
            provider=MailboxConnection.PROVIDER_GOOGLE,
            access_token=access_token,
            timeout=timeout,
        )
        for item in list_payload.get('messages') or []:
            msg_id = str(item.get('id') or '').strip()
            if msg_id and msg_id not in seen_ids:
                seen_ids.add(msg_id)
                message_ids.append(msg_id)

    parsed_messages: list[dict] = []
    for msg_id in message_ids[:max_messages]:
        detail_url = f"{config['messages_url']}/{urllib.parse.quote(msg_id, safe='')}?format=full"
        status, msg_payload = _provider_get_json(
            detail_url,
            provider=MailboxConnection.PROVIDER_GOOGLE,
            access_token=access_token,
            timeout=timeout,
            allow_not_found=True,
        )
        if status == 404 or not msg_payload:
            continue
        parsed = _parse_gmail_message(msg_payload, mailbox_email)
        if parsed and parsed['external_message_id']:
            parsed_messages.append(parsed)

    parsed_messages.sort(key=lambda m: m['sent_at'])
    return {
        'messages': parsed_messages,
        'next_cursor': next_cursor,
    }


def _parse_microsoft_recipients(raw_list) -> list[str]:
    result: list[str] = []
    for entry in raw_list or []:
        if not isinstance(entry, dict):
            continue
        addr = str(((entry.get('emailAddress') or {}).get('address') or '')).strip().lower()
        if not addr or addr in result:
            continue
        try:
            validate_email(addr)
        except ValidationError:
            continue
        result.append(addr)
    return result


def _parse_microsoft_message(item: dict, mailbox_email: str, default_direction: str) -> dict | None:
    if not isinstance(item, dict) or item.get('@removed') or item.get('isDraft'):
        return None

    from_addr = str(
        (((item.get('from') or {}).get('emailAddress') or {}).get('address') or '')
    ).strip().lower()
    try:
        if from_addr:
            validate_email(from_addr)
    except ValidationError:
        from_addr = ''

    to_emails = _parse_microsoft_recipients(item.get('toRecipients'))
    cc_emails = _parse_microsoft_recipients(item.get('ccRecipients'))
    bcc_emails = _parse_microsoft_recipients(item.get('bccRecipients'))

    body_obj = item.get('body') or {}
    raw_content = str(body_obj.get('content') or '')
    if str(body_obj.get('contentType') or '').lower() == 'html':
        body_text = _strip_html_to_text(raw_content)
    else:
        body_text = raw_content.strip()
    if not body_text:
        body_text = str(item.get('bodyPreview') or '').strip()

    normalized_mailbox = (mailbox_email or '').strip().lower()
    if normalized_mailbox and from_addr == normalized_mailbox:
        direction = 'outbound'
    else:
        direction = default_direction

    sent_at = _parse_iso_timestamp(item.get('sentDateTime') or item.get('receivedDateTime'))

    return {
        'external_message_id': str(item.get('id') or '').strip(),
        'internet_message_id': str(item.get('internetMessageId') or '').strip()[:255],
        'subject': str(item.get('subject') or '').strip()[:255],
        'from_email': from_addr,
        'to_emails': to_emails,
        'cc_emails': cc_emails,
        'bcc_emails': bcc_emails,
        'body': body_text[:20000],
        'direction': direction,
        'sent_at': sent_at,
        'attachment_count': 1 if item.get('hasAttachments') else 0,
    }


def fetch_microsoft_messages_for_sync(
    *,
    access_token: str,
    sync_cursor: str = '',
    mailbox_email: str = '',
    lookback_days: int = 7,
    max_messages: int = 50,
) -> dict:
    config = get_mailbox_provider_config(
        MailboxConnection.PROVIDER_MICROSOFT,
        mode=MailboxConnection.MODE_TWO_WAY,
    )
    timeout = float(getattr(settings, 'OAUTH_HTTP_TIMEOUT', 10.0))

    stored_cursors: dict[str, str] = {}
    if sync_cursor:
        try:
            decoded = json.loads(sync_cursor)
            if isinstance(decoded, dict):
                for key in ('inbox', 'sentitems'):
                    val = decoded.get(key)
                    if isinstance(val, str) and val.startswith(_GRAPH_API_PREFIX):
                        stored_cursors[key] = val
        except (ValueError, TypeError):
            stored_cursors = {}

    cutoff = timezone.now() - timedelta(days=max(1, int(lookback_days)))
    select_fields = (
        'id,internetMessageId,subject,from,toRecipients,ccRecipients,'
        'bccRecipients,body,bodyPreview,sentDateTime,receivedDateTime,isDraft,hasAttachments'
    )
    folder_specs = (
        ('inbox', config['inbox_delta_url'], 'inbound'),
        ('sentitems', config['sent_delta_url'], 'outbound'),
    )
    next_cursors: dict[str, str] = {}
    by_msg_id: dict[str, dict] = {}
    is_initial = not stored_cursors

    for folder_key, base_delta_url, default_direction in folder_specs:
        initial_url = (
            f"{base_delta_url}?$select={urllib.parse.quote(select_fields, safe=',')}"
            f"&$top={max(1, min(100, int(max_messages)))}"
        )
        next_url = stored_cursors.get(folder_key) or initial_url
        was_incremental = folder_key in stored_cursors
        pages = 0
        delta_link = ''

        while next_url and pages < 5:
            if not next_url.startswith(_GRAPH_API_PREFIX):
                raise MailboxProviderError('Invalid Microsoft Graph sync link returned.')
            pages += 1
            status, payload = _provider_get_json(
                next_url,
                provider=MailboxConnection.PROVIDER_MICROSOFT,
                access_token=access_token,
                timeout=timeout,
                extra_headers={'Prefer': 'outlook.body-content-type="text"'},
                allow_gone=True,
            )
            if status == 410:
                if was_incremental:
                    was_incremental = False
                    next_url = initial_url
                    continue
                break

            for item in payload.get('value') or []:
                parsed = _parse_microsoft_message(item, mailbox_email, default_direction)
                if not parsed or not parsed['external_message_id']:
                    continue
                if not was_incremental and parsed['sent_at'] < cutoff:
                    continue
                by_msg_id[parsed['external_message_id']] = parsed

            delta_link = str(payload.get('@odata.deltaLink') or '').strip()
            next_link = str(payload.get('@odata.nextLink') or '').strip()
            if delta_link:
                next_cursors[folder_key] = delta_link
                break
            next_url = next_link

        if folder_key not in next_cursors and delta_link:
            next_cursors[folder_key] = delta_link
        elif folder_key not in next_cursors and next_url.startswith(_GRAPH_API_PREFIX):
            next_cursors[folder_key] = next_url

    messages = sorted(by_msg_id.values(), key=lambda m: m['sent_at'])
    if is_initial and len(messages) > max_messages:
        messages = messages[-max_messages:]

    return {
        'messages': messages,
        'next_cursor': json.dumps(next_cursors),
    }


def fetch_mailbox_messages_for_sync(
    *,
    provider: str,
    access_token: str,
    sync_cursor: str = '',
    mailbox_email: str = '',
    lookback_days: int = 7,
    max_messages: int = 50,
) -> dict:
    if provider == MailboxConnection.PROVIDER_GOOGLE:
        return fetch_gmail_messages_for_sync(
            access_token=access_token,
            sync_cursor=sync_cursor,
            mailbox_email=mailbox_email,
            lookback_days=lookback_days,
            max_messages=max_messages,
        )
    if provider == MailboxConnection.PROVIDER_MICROSOFT:
        return fetch_microsoft_messages_for_sync(
            access_token=access_token,
            sync_cursor=sync_cursor,
            mailbox_email=mailbox_email,
            lookback_days=lookback_days,
            max_messages=max_messages,
        )
    raise ValueError(f'Unsupported mailbox provider: {provider}')
