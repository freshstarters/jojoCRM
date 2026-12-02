import base64
from email.message import EmailMessage
import hashlib
import hmac
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from ..models import MailboxConnection

MAILBOX_OAUTH_SESSION_KEY = 'mailbox_oauth_pending'
MAILBOX_OAUTH_STATE_TTL_SECONDS = 600

GOOGLE_MAILBOX_SCOPES = (
    'https://www.googleapis.com/auth/gmail.send '
    'https://www.googleapis.com/auth/userinfo.email'
)
MICROSOFT_MAILBOX_SCOPES = (
    'https://graph.microsoft.com/Mail.Send '
    'https://graph.microsoft.com/User.Read '
    'offline_access'
)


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


def get_mailbox_provider_config(provider: str) -> dict:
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
            'scopes': GOOGLE_MAILBOX_SCOPES,
            'auth_url': 'https://accounts.google.com/o/oauth2/v2/auth',
            'token_url': 'https://oauth2.googleapis.com/token',
            'userinfo_url': 'https://openidconnect.googleapis.com/v1/userinfo',
            'revoke_url': 'https://oauth2.googleapis.com/revoke',
            'send_url': 'https://gmail.googleapis.com/gmail/v1/users/me/messages/send',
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
            'scopes': MICROSOFT_MAILBOX_SCOPES,
            'auth_url': f'https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/authorize',
            'token_url': f'https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token',
            'me_url': 'https://graph.microsoft.com/v1.0/me',
            'send_url': 'https://graph.microsoft.com/v1.0/me/sendMail',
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


def build_mailbox_authorization_url(request, provider: str, user) -> str:
    config = get_mailbox_provider_config(provider)
    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(48)

    request.session[MAILBOX_OAUTH_SESSION_KEY] = {
        'provider': provider,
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
    config = get_mailbox_provider_config(provider)
    pending = request.session.pop(MAILBOX_OAUTH_SESSION_KEY, None)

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

    return {
        'provider': provider,
        'email': email,
        'provider_account_id': account_id,
        'scope': str(token_payload.get('scope') or config['scopes']),
        'access_token': access_token,
        'refresh_token': refresh_token,
        'expires_in': max(60, expires_in_int),
    }


def refresh_mailbox_access_token(provider: str, refresh_token: str) -> dict:
    config = get_mailbox_provider_config(provider)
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
