from datetime import timedelta
import ipaddress

from django.contrib.sessions.models import Session
from django.db.models import F
from django.utils import timezone

from ..helpers.crm_errors import CrmDomainError
from ..integrations.geolocation import resolve_client_ip
from .cache_service import (
    DOMAIN_MEMBERS,
    DOMAIN_ROLES,
    invalidate_workspace_cache,
    safe_cache_delete,
    safe_cache_get,
    safe_cache_set,
)

SESSION_VERSION_KEY = '_jojocrm_session_version'
# Upper bound on non-expired session rows decoded per invalidation. Revocation itself is
# enforced on every request by ActiveSessionEnforcementMiddleware via session_version, so
# deleting rows here is cleanup only and never needs an unbounded table scan.
MAX_SESSION_SCAN = 200
SESSION_TOUCH_THROTTLE_SECONDS = 300


def parse_device_label(user_agent: str | None) -> str:
    """Parse a clean, readable browser/OS label from User-Agent without external packages."""
    ua = str(user_agent or '').strip()
    if not ua:
        return 'Browser session'
    low = ua.lower()

    if 'edg/' in low or 'edge/' in low:
        browser = 'Microsoft Edge'
    elif 'opr/' in low or 'opera' in low:
        browser = 'Opera'
    elif 'firefox/' in low:
        browser = 'Firefox'
    elif 'chrome/' in low and 'chromium' not in low:
        browser = 'Chrome'
    elif 'chromium/' in low:
        browser = 'Chromium'
    elif 'safari/' in low and 'chrome/' not in low:
        browser = 'Safari'
    elif 'curl/' in low:
        browser = 'curl'
    else:
        browser = 'Browser'

    if 'iphone' in low:
        os_name = 'iPhone'
    elif 'ipad' in low:
        os_name = 'iPad'
    elif 'android' in low:
        os_name = 'Android'
    elif 'windows' in low:
        os_name = 'Windows'
    elif 'mac os x' in low or 'macintosh' in low:
        os_name = 'macOS'
    elif 'cros' in low:
        os_name = 'ChromeOS'
    elif 'linux' in low:
        os_name = 'Linux'
    else:
        os_name = ''

    return f'{browser} on {os_name}' if os_name else browser


def _safe_client_ip(request) -> str | None:
    if request is None:
        return None
    try:
        raw_ip = resolve_client_ip(request)
    except Exception:
        raw_ip = (request.META.get('REMOTE_ADDR') or '').strip()
    if not raw_ip:
        return None
    try:
        return str(ipaddress.ip_address(raw_ip))
    except ValueError:
        return None


def _ensure_session_key(request) -> str:
    if request is None or not hasattr(request, 'session'):
        return ''
    session_key = getattr(request.session, 'session_key', None)
    if not session_key:
        try:
            request.session.save()
            session_key = getattr(request.session, 'session_key', None)
        except Exception:
            return ''
    return str(session_key or '')[:64]


def _get_session_expiry(request):
    try:
        return request.session.get_expiry_date()
    except Exception:
        return timezone.now() + timedelta(days=14)


def sync_session_version(request, user) -> None:
    """Store the user's current session_version inside the active Django session."""
    if request is None or not hasattr(request, 'session') or user is None:
        return
    request.session[SESSION_VERSION_KEY] = getattr(user, 'session_version', 1)


def record_user_session(request, user) -> None:
    """Create or update a tracked UserSession row for the current authenticated session."""
    if request is None or user is None or not getattr(user, 'pk', None):
        return
    if not getattr(user, 'workspace_id', None):
        return
    session_key = _ensure_session_key(request)
    if not session_key:
        return

    from ..models import UserSession

    ua = str(request.META.get('HTTP_USER_AGENT') or '')[:512]
    device_label = parse_device_label(ua)[:120]
    ip_addr = _safe_client_ip(request)
    now = timezone.now()
    expires_at = _get_session_expiry(request)
    session_ver = int(getattr(user, 'session_version', 1) or 1)

    UserSession.objects.update_or_create(
        session_key=session_key,
        defaults={
            'user': user,
            'workspace_id': user.workspace_id,
            'session_version': session_ver,
            'user_agent': ua,
            'device_label': device_label,
            'ip_address': ip_addr,
            'last_seen_at': now,
            'expires_at': expires_at,
            'revoked_at': None,
        },
    )


def _touch_cache_key(session_key: str) -> str:
    return f'sess:touch:{session_key}'


def touch_user_session(request, user) -> None:
    """Throttled update of last_seen_at (every 5 min), backfilling pre-existing sessions.

    Uses cache-backed throttling so hot cached API requests execute zero extra DB queries.
    """
    if request is None or user is None or not getattr(user, 'pk', None):
        return
    if not getattr(user, 'workspace_id', None):
        return
    session_key = getattr(getattr(request, 'session', None), 'session_key', None)
    if not session_key:
        return

    cache_key = _touch_cache_key(session_key)
    if safe_cache_get(cache_key) == user.pk:
        return

    from ..models import UserSession

    now = timezone.now()
    existing = (
        UserSession.objects.filter(session_key=session_key)
        .only('id', 'user_id', 'last_seen_at', 'revoked_at')
        .first()
    )
    if existing is None:
        record_user_session(request, user)
    elif existing.user_id != user.pk or existing.revoked_at is not None:
        record_user_session(request, user)
    elif (now - existing.last_seen_at).total_seconds() >= SESSION_TOUCH_THROTTLE_SECONDS:
        UserSession.objects.filter(pk=existing.pk).update(
            last_seen_at=now,
            expires_at=_get_session_expiry(request),
            ip_address=_safe_client_ip(request) or None,
        )
    safe_cache_set(cache_key, user.pk, timeout=SESSION_TOUCH_THROTTLE_SECONDS)


def mark_session_logged_out(session_key: str | None) -> None:
    """Mark a tracked UserSession row as revoked when its user signs out cleanly."""
    clean_key = str(session_key or '').strip()
    if not clean_key:
        return
    safe_cache_delete(_touch_cache_key(clean_key))
    from ..models import UserSession

    UserSession.objects.filter(session_key=clean_key, revoked_at__isnull=True).update(
        revoked_at=timezone.now()
    )


def invalidate_user_sessions(user, *, exclude_session_key: str | None = None) -> int:
    """Bump session_version, revoke tracked sessions, and delete matching Django DB sessions."""
    if user is None or not user.pk:
        return 0

    from ..models import UserSession

    type(user).objects.filter(pk=user.pk).update(
        session_version=F('session_version') + 1
    )
    user.refresh_from_db(fields=['session_version'])
    invalidate_workspace_cache(
        getattr(user, 'workspace_id', None),
        domains=(DOMAIN_MEMBERS, DOMAIN_ROLES),
    )

    now = timezone.now()
    Session.objects.filter(expire_date__lt=now).delete()

    # Keep the excluded (current) session aligned to the new session_version.
    tracked_qs = UserSession.objects.filter(user=user, revoked_at__isnull=True)
    if exclude_session_key:
        UserSession.objects.filter(
            user=user,
            session_key=exclude_session_key,
        ).update(session_version=user.session_version, revoked_at=None, last_seen_at=now)
        tracked_qs = tracked_qs.exclude(session_key=exclude_session_key)

    tracked_keys = list(tracked_qs.values_list('session_key', flat=True))
    if tracked_keys:
        tracked_qs.update(revoked_at=now)
        Session.objects.filter(session_key__in=tracked_keys).delete()
        for tk in tracked_keys:
            safe_cache_delete(_touch_cache_key(tk))

    qs = Session.objects.filter(expire_date__gte=now).order_by('-expire_date')
    if exclude_session_key:
        qs = qs.exclude(session_key=exclude_session_key)

    target_user_id = str(user.pk)
    keys_to_delete = list(tracked_keys)
    seen_keys = set(keys_to_delete)
    for session in qs[:MAX_SESSION_SCAN]:
        if session.session_key in seen_keys:
            continue
        try:
            decoded = session.get_decoded()
        except Exception:
            continue
        if str(decoded.get('_auth_user_id', '')) == target_user_id:
            keys_to_delete.append(session.session_key)
            seen_keys.add(session.session_key)

    if keys_to_delete:
        Session.objects.filter(session_key__in=keys_to_delete).delete()
    return len(keys_to_delete)


def serialize_user_session(session_row, *, current_session_key: str) -> dict:
    is_current = bool(current_session_key and session_row.session_key == current_session_key)
    return {
        'id': session_row.id,
        'device_label': session_row.device_label or 'Browser session',
        'ip_address': session_row.ip_address or '',
        'is_current': is_current,
        'created_at': session_row.created_at.isoformat() if session_row.created_at else None,
        'last_seen_at': session_row.last_seen_at.isoformat() if session_row.last_seen_at else None,
        'expires_at': session_row.expires_at.isoformat() if session_row.expires_at else None,
    }


def list_user_active_sessions(request, user) -> dict:
    """List non-revoked, non-expired tracked sessions for the signed-in user."""
    from ..models import UserSession

    now = timezone.now()
    current_key = _ensure_session_key(request)
    if current_key:
        touch_user_session(request, user)

    rows = list(
        UserSession.objects.filter(user=user, revoked_at__isnull=True)
        .filter(expires_at__isnull=True)
        | UserSession.objects.filter(
            user=user,
            revoked_at__isnull=True,
            expires_at__gt=now,
        )
    )
    # Cross-check that underlying django_session rows still exist for non-current sessions.
    session_keys = [row.session_key for row in rows]
    live_db_keys = set(
        Session.objects.filter(session_key__in=session_keys, expire_date__gt=now).values_list(
            'session_key', flat=True
        )
    )
    active_rows = []
    stale_ids = []
    for row in rows:
        if row.session_key == current_key or row.session_key in live_db_keys:
            active_rows.append(row)
        else:
            stale_ids.append(row.id)
    if stale_ids:
        UserSession.objects.filter(id__in=stale_ids).update(revoked_at=now)

    active_rows.sort(
        key=lambda r: (
            0 if (current_key and r.session_key == current_key) else 1,
            -(r.last_seen_at.timestamp() if r.last_seen_at else 0),
        )
    )
    serialized = [
        serialize_user_session(row, current_session_key=current_key)
        for row in active_rows
    ]
    other_count = sum(1 for item in serialized if not item['is_current'])
    return {
        'sessions': serialized,
        'active_count': len(serialized),
        'other_sessions_count': other_count,
    }


def revoke_single_user_session(request, user, session_id: int) -> dict:
    """Revoke one specific non-current session owned by the signed-in user."""
    from ..models import UserSession

    current_key = str(getattr(getattr(request, 'session', None), 'session_key', '') or '')
    target = UserSession.objects.filter(
        id=session_id,
        user=user,
        revoked_at__isnull=True,
    ).first()
    if target is None:
        raise CrmDomainError('Session not found.', status_code=404)
    if current_key and target.session_key == current_key:
        raise CrmDomainError(
            'Cannot revoke your current device session here. Use Sign out instead.',
            status_code=400,
        )
    target.revoked_at = timezone.now()
    target.save(update_fields=['revoked_at'])
    safe_cache_delete(_touch_cache_key(target.session_key))
    Session.objects.filter(session_key=target.session_key).delete()
    return {
        'revoked': True,
        'id': target.id,
        'device_label': target.device_label or 'Browser session',
    }
