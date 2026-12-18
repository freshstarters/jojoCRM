"""Service layer for S5.4 workspace theme tokens, presets, logos, and personal appearance."""

import hashlib
import os
import re
import struct
import zlib

from django.db import transaction
from django.utils import timezone

from ..helpers.crm_errors import CrmDomainError
from ..models import AuditLog, User, UserAppearancePreference, WorkspaceTheme
from .audit_service import record_audit_event
from .cache_service import DOMAIN_CATALOG, DOMAIN_MEMBERS, invalidate_workspace_cache
from .role_service import is_workspace_owner

ALLOWED_MODES = ('light', 'dark')
ALLOWED_ACCENT_PRESETS = (
    'blue',
    'slate',
    'emerald',
    'indigo',
    'sky',
    'cyan',
    'teal',
    'green',
    'lime',
    'amber',
    'orange',
    'red',
    'rose',
    'pink',
    'fuchsia',
    'purple',
    'violet',
    'zinc',
    'stone',
    'gold',
)
ALLOWED_FONTS = (
    'inter',
    'jakarta',
    'system',
    'dm_sans',
    'manrope',
    'work_sans',
    'nunito',
    'ibm_plex',
    'space_grotesk',
    'outfit',
    'rubik',
    'lato',
    'source_sans',
    'roboto',
    'poppins',
)

HEX_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')

MAX_LOGO_SIZE_BYTES = 2 * 1024 * 1024  # 2 MB

THEME_PRESETS = {
    'default_blue': {
        'key': 'default_blue',
        'label': 'Default Blue',
        'mode': 'light',
        'accent_preset': 'blue',
        'primary_color': '#2563EB',
        'accent_color': '#0EA5E9',
        'surface_color': '#EEF2F7',
        'font_key': 'inter',
    },
    'slate_minimal': {
        'key': 'slate_minimal',
        'label': 'Slate Minimal',
        'mode': 'light',
        'accent_preset': 'slate',
        'primary_color': '#334155',
        'accent_color': '#64748B',
        'surface_color': '#F1F5F9',
        'font_key': 'inter',
    },
    'emerald_ops': {
        'key': 'emerald_ops',
        'label': 'Emerald Operations',
        'mode': 'light',
        'accent_preset': 'emerald',
        'primary_color': '#059669',
        'accent_color': '#14B8A6',
        'surface_color': '#ECFDF5',
        'font_key': 'jakarta',
    },
    'indigo_studio': {
        'key': 'indigo_studio',
        'label': 'Indigo Studio',
        'mode': 'light',
        'accent_preset': 'indigo',
        'primary_color': '#4F46E5',
        'accent_color': '#8B5CF6',
        'surface_color': '#EEF2FF',
        'font_key': 'jakarta',
    },
    'warm_amber': {
        'key': 'warm_amber',
        'label': 'Warm Amber',
        'mode': 'light',
        'accent_preset': 'slate',
        'primary_color': '#D97706',
        'accent_color': '#F59E0B',
        'surface_color': '#FFFBEB',
        'font_key': 'system',
    },
}


def user_can_manage_theme(user, workspace) -> bool:
    """Return True when caller is workspace Owner or holds theme_and_layouts switch."""
    if not user or not getattr(user, 'is_authenticated', False) or workspace is None:
        return False
    if not getattr(user, 'is_active', False) or not getattr(user, 'email_verified', False):
        return False
    if getattr(user, 'workspace_id', None) != workspace.id:
        return False
    if is_workspace_owner(user, workspace):
        return True
    role = getattr(user, 'role', None)
    return bool(
        role is not None
        and role.workspace_id == workspace.id
        and getattr(role, 'theme_and_layouts', False)
    )


def _validate_choice(value, allowed: tuple[str, ...], field_name: str, *, allow_empty: bool = False) -> str:
    if value is None:
        if allow_empty:
            return ''
        raise CrmDomainError(f'{field_name} is required.', status_code=400)
    if not isinstance(value, str):
        raise CrmDomainError(
            f'{field_name} must be a valid preset string. Custom CSS values are not accepted.',
            status_code=400,
        )
    cleaned = value.strip().lower()
    if cleaned == '' and allow_empty:
        return ''
    if cleaned not in allowed:
        raise CrmDomainError(
            f'{field_name} must be one of: {", ".join(allowed)}. Custom CSS values are not accepted.',
            status_code=400,
        )
    return cleaned


def _validate_hex_color(value, field_name: str, *, allow_empty: bool = True) -> str:
    if value is None:
        if allow_empty:
            return ''
        raise CrmDomainError(f'{field_name} is required.', status_code=400)
    if not isinstance(value, str):
        raise CrmDomainError(
            f'{field_name} must be a 6-digit hex color (e.g. #2563EB). CSS expressions are not accepted.',
            status_code=400,
        )
    cleaned = value.strip()
    if cleaned == '' and allow_empty:
        return ''
    if not HEX_COLOR_RE.match(cleaned):
        raise CrmDomainError(
            f'{field_name} must be a 6-digit hex color (e.g. #2563EB). CSS expressions are not accepted.',
            status_code=400,
        )
    return cleaned.upper()


def _detect_image_mime(data: bytes) -> str | None:
    if len(data) < 12:
        return None
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png'
    if data[:3] == b'\xff\xd8\xff':
        return 'image/jpeg'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return None


def _sanitize_logo_filename(raw_name: str | None) -> str:
    base = os.path.basename((raw_name or 'logo').strip())
    cleaned = re.sub(r'[\x00-\x1f\x7f]+', '', base).strip()
    return (cleaned or 'logo')[:255]


def _serialize_workspace_theme(theme_obj: WorkspaceTheme | None, workspace) -> dict:
    if theme_obj is None:
        default_preset = THEME_PRESETS['default_blue']
        return {
            'preset_key': default_preset['key'],
            'mode': default_preset['mode'],
            'accent_preset': default_preset['accent_preset'],
            'primary_color': default_preset['primary_color'],
            'accent_color': default_preset['accent_color'],
            'surface_color': default_preset['surface_color'],
            'font_key': default_preset['font_key'],
            'has_logo': False,
            'logo_url': None,
            'logo_filename': '',
            'logo_mime_type': '',
            'updated_at': None,
        }

    has_logo = bool(theme_obj.logo_bytes)
    logo_url = None
    if has_logo:
        version = int(theme_obj.logo_updated_at.timestamp()) if theme_obj.logo_updated_at else 1
        logo_url = f'/api/v1/workspaces/{workspace.slug}/theme/logo/?v={version}'

    return {
        'preset_key': theme_obj.preset_key or 'default_blue',
        'mode': theme_obj.mode or 'light',
        'accent_preset': theme_obj.accent_preset or 'blue',
        'primary_color': theme_obj.primary_color or '',
        'accent_color': theme_obj.accent_color or '',
        'surface_color': theme_obj.surface_color or '',
        'font_key': theme_obj.font_key or 'inter',
        'has_logo': has_logo,
        'logo_url': logo_url,
        'logo_filename': theme_obj.logo_filename or '',
        'logo_mime_type': theme_obj.logo_mime_type or '',
        'updated_at': theme_obj.updated_at.isoformat() if theme_obj.updated_at else None,
    }


def _serialize_personal_preferences(pref_obj: UserAppearancePreference | None) -> dict:
    if pref_obj is None:
        return {
            'mode': '',
            'accent_preset': '',
            'font_key': '',
            'updated_at': None,
        }
    return {
        'mode': pref_obj.mode or '',
        'accent_preset': pref_obj.accent_preset or '',
        'font_key': pref_obj.font_key or '',
        'updated_at': pref_obj.updated_at.isoformat() if pref_obj.updated_at else None,
    }


def serialize_theme_bundle(workspace, user) -> dict:
    """Return workspace theme defaults, personal overrides, effective resolved tokens, and presets."""
    theme_obj = WorkspaceTheme.objects.filter(workspace=workspace).first()
    pref_obj = (
        UserAppearancePreference.objects.filter(user=user).first()
        if user is not None and getattr(user, 'is_authenticated', False)
        else None
    )

    ws_data = _serialize_workspace_theme(theme_obj, workspace)
    personal_data = _serialize_personal_preferences(pref_obj)

    personal_mode = personal_data['mode']
    personal_accent = personal_data['accent_preset']
    personal_font = personal_data['font_key']

    effective_mode = personal_mode or ws_data['mode']
    effective_accent_preset = personal_accent or ws_data['accent_preset']
    effective_font_key = personal_font or ws_data['font_key']

    # Personal accent preset overrides workspace custom primary/accent colors for this user's view.
    if personal_accent:
        effective_primary_color = ''
        effective_accent_color = ''
    else:
        effective_primary_color = ws_data['primary_color']
        effective_accent_color = ws_data['accent_color']

    effective = {
        'mode': effective_mode,
        'accent_preset': effective_accent_preset,
        'primary_color': effective_primary_color,
        'accent_color': effective_accent_color,
        'surface_color': ws_data['surface_color'],
        'font_key': effective_font_key,
        'has_logo': ws_data['has_logo'],
        'logo_url': ws_data['logo_url'],
    }

    return {
        'effective': effective,
        'workspace_theme': ws_data,
        'personal_preferences': personal_data,
        'presets': list(THEME_PRESETS.values()),
        'allowed_modes': list(ALLOWED_MODES),
        'allowed_accent_presets': list(ALLOWED_ACCENT_PRESETS),
        'allowed_fonts': list(ALLOWED_FONTS),
        'can_manage_theme': user_can_manage_theme(user, workspace),
    }


def update_workspace_theme(workspace, user, payload: dict) -> dict:
    """Update or reset workspace-wide theme tokens (requires Owner or theme_and_layouts switch)."""
    if not user_can_manage_theme(user, workspace):
        raise CrmDomainError(
            'Only the workspace owner or a role with theme-and-layouts access can update workspace theme tokens.',
            status_code=403,
        )

    if not isinstance(payload, dict):
        raise CrmDomainError('Request body must be a JSON object.', status_code=400)

    if payload.get('reset') is True:
        default_preset = THEME_PRESETS['default_blue']
        with transaction.atomic():
            obj, created = WorkspaceTheme.objects.update_or_create(
                workspace=workspace,
                defaults={
                    'preset_key': default_preset['key'],
                    'mode': default_preset['mode'],
                    'accent_preset': default_preset['accent_preset'],
                    'primary_color': default_preset['primary_color'],
                    'accent_color': default_preset['accent_color'],
                    'surface_color': default_preset['surface_color'],
                    'font_key': default_preset['font_key'],
                    'updated_by': user,
                },
            )
            record_audit_event(
                workspace=workspace,
                object_type='workspace_theme',
                object_id=obj.id,
                record_label=workspace.name,
                field_name='theme_tokens',
                previous_value=None if created else 'custom',
                new_value='default_blue',
                actor_user=user,
                action=AuditLog.ACTION_UPDATE,
            )
        invalidate_workspace_cache(workspace.id, domains=(DOMAIN_CATALOG,))
        return serialize_theme_bundle(workspace, user)

    existing = WorkspaceTheme.objects.filter(workspace=workspace).first()
    base = _serialize_workspace_theme(existing, workspace)

    preset_key = base['preset_key']
    mode = base['mode']
    accent_preset = base['accent_preset']
    primary_color = base['primary_color']
    accent_color = base['accent_color']
    surface_color = base['surface_color']
    font_key = base['font_key']

    if 'preset_key' in payload:
        raw_preset = payload.get('preset_key')
        if not isinstance(raw_preset, str):
            raise CrmDomainError('preset_key must be a valid theme preset key.', status_code=400)
        cleaned_preset = raw_preset.strip().lower()
        if cleaned_preset == 'custom':
            preset_key = 'custom'
        elif cleaned_preset in THEME_PRESETS:
            preset_data = THEME_PRESETS[cleaned_preset]
            preset_key = preset_data['key']
            mode = preset_data['mode']
            accent_preset = preset_data['accent_preset']
            primary_color = preset_data['primary_color']
            accent_color = preset_data['accent_color']
            surface_color = preset_data['surface_color']
            font_key = preset_data['font_key']
        else:
            raise CrmDomainError(
                f'preset_key must be one of: {", ".join(THEME_PRESETS.keys())}, custom.',
                status_code=400,
            )

    if 'mode' in payload:
        mode = _validate_choice(payload.get('mode'), ALLOWED_MODES, 'mode')
    if 'accent_preset' in payload:
        accent_preset = _validate_choice(
            payload.get('accent_preset'), ALLOWED_ACCENT_PRESETS, 'accent_preset'
        )
    if 'font_key' in payload:
        font_key = _validate_choice(payload.get('font_key'), ALLOWED_FONTS, 'font_key')
    if 'primary_color' in payload:
        primary_color = _validate_hex_color(payload.get('primary_color'), 'primary_color')
    if 'accent_color' in payload:
        accent_color = _validate_hex_color(payload.get('accent_color'), 'accent_color')
    if 'surface_color' in payload:
        surface_color = _validate_hex_color(payload.get('surface_color'), 'surface_color')

    # If any individual token was explicitly customized without choosing a preset, mark preset_key as custom
    # when it differs from the chosen preset.
    if preset_key in THEME_PRESETS:
        p = THEME_PRESETS[preset_key]
        if (
            mode != p['mode']
            or accent_preset != p['accent_preset']
            or primary_color != p['primary_color']
            or accent_color != p['accent_color']
            or surface_color != p['surface_color']
            or font_key != p['font_key']
        ):
            preset_key = 'custom'

    with transaction.atomic():
        obj, created = WorkspaceTheme.objects.update_or_create(
            workspace=workspace,
            defaults={
                'preset_key': preset_key,
                'mode': mode,
                'accent_preset': accent_preset,
                'primary_color': primary_color,
                'accent_color': accent_color,
                'surface_color': surface_color,
                'font_key': font_key,
                'updated_by': user,
            },
        )
        record_audit_event(
            workspace=workspace,
            object_type='workspace_theme',
            object_id=obj.id,
            record_label=workspace.name,
            field_name='theme_tokens',
            previous_value=None if created else base['preset_key'],
            new_value=f'{preset_key}:{mode}:{accent_preset}:{font_key}',
            actor_user=user,
            action=AuditLog.ACTION_CREATE if created else AuditLog.ACTION_UPDATE,
        )

    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_CATALOG,))
    return serialize_theme_bundle(workspace, user)


def upload_workspace_logo(workspace, user, *, filename: str, data: bytes) -> dict:
    """Validate and store a custom PNG/JPEG/WEBP workspace logo (requires theme_and_layouts)."""
    if not user_can_manage_theme(user, workspace):
        raise CrmDomainError(
            'Only the workspace owner or a role with theme-and-layouts access can upload a workspace logo.',
            status_code=403,
        )

    raw_bytes = bytes(data) if isinstance(data, (bytes, bytearray)) else b''
    if not raw_bytes:
        raise CrmDomainError('Logo image file cannot be empty.', status_code=400)
    if len(raw_bytes) > MAX_LOGO_SIZE_BYTES:
        raise CrmDomainError('Logo image exceeds the maximum allowed size of 2 MB.', status_code=400)

    detected_mime = _detect_image_mime(raw_bytes)
    if detected_mime is None:
        raise CrmDomainError(
            'Logo must be a valid PNG, JPEG, or WEBP image. SVG and other formats are not accepted.',
            status_code=400,
        )

    safe_name = _sanitize_logo_filename(filename)
    now = timezone.now()

    with transaction.atomic():
        obj, created = WorkspaceTheme.objects.get_or_create(workspace=workspace)
        previous_name = obj.logo_filename or None
        obj.logo_bytes = raw_bytes
        obj.logo_mime_type = detected_mime
        obj.logo_filename = safe_name
        obj.logo_updated_at = now
        obj.updated_by = user
        obj.save(
            update_fields=[
                'logo_bytes',
                'logo_mime_type',
                'logo_filename',
                'logo_updated_at',
                'updated_by',
                'updated_at',
            ]
        )
        record_audit_event(
            workspace=workspace,
            object_type='workspace_theme',
            object_id=obj.id,
            record_label=workspace.name,
            field_name='logo',
            previous_value=None if created else previous_name,
            new_value=safe_name,
            actor_user=user,
            action=AuditLog.ACTION_UPDATE,
        )

    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_CATALOG,))
    return serialize_theme_bundle(workspace, user)


def delete_workspace_logo(workspace, user) -> dict:
    """Remove the custom workspace logo (requires theme_and_layouts)."""
    if not user_can_manage_theme(user, workspace):
        raise CrmDomainError(
            'Only the workspace owner or a role with theme-and-layouts access can remove the workspace logo.',
            status_code=403,
        )

    with transaction.atomic():
        obj = WorkspaceTheme.objects.filter(workspace=workspace).first()
        if obj is not None and obj.logo_bytes:
            previous_name = obj.logo_filename or 'logo'
            obj.logo_bytes = None
            obj.logo_mime_type = ''
            obj.logo_filename = ''
            obj.logo_updated_at = None
            obj.updated_by = user
            obj.save(
                update_fields=[
                    'logo_bytes',
                    'logo_mime_type',
                    'logo_filename',
                    'logo_updated_at',
                    'updated_by',
                    'updated_at',
                ]
            )
            record_audit_event(
                workspace=workspace,
                object_type='workspace_theme',
                object_id=obj.id,
                record_label=workspace.name,
                field_name='logo',
                previous_value=previous_name,
                new_value=None,
                actor_user=user,
                action=AuditLog.ACTION_DELETE,
            )

    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_CATALOG,))
    return serialize_theme_bundle(workspace, user)


def get_workspace_logo_payload(workspace) -> tuple[bytes, str]:
    """Return (logo_bytes, mime_type) for a workspace or raise 404 CrmDomainError."""
    obj = WorkspaceTheme.objects.filter(workspace=workspace).only('logo_bytes', 'logo_mime_type').first()
    if obj is None or not obj.logo_bytes:
        raise CrmDomainError('No custom logo is configured for this workspace.', status_code=404)
    return bytes(obj.logo_bytes), (obj.logo_mime_type or 'image/png')


def update_personal_appearance(workspace, user, payload: dict) -> dict:
    """Update or reset the current user's personal appearance preferences."""
    if not isinstance(payload, dict):
        raise CrmDomainError('Request body must be a JSON object.', status_code=400)

    if payload.get('reset') is True:
        UserAppearancePreference.objects.filter(user=user).delete()
        invalidate_workspace_cache(workspace.id, domains=(DOMAIN_MEMBERS,))
        return serialize_theme_bundle(workspace, user)

    existing = UserAppearancePreference.objects.filter(user=user).first()
    mode = existing.mode if existing else ''
    accent_preset = existing.accent_preset if existing else ''
    font_key = existing.font_key if existing else ''

    if 'mode' in payload:
        mode = _validate_choice(payload.get('mode'), ALLOWED_MODES, 'mode', allow_empty=True)
    if 'accent_preset' in payload:
        accent_preset = _validate_choice(
            payload.get('accent_preset'), ALLOWED_ACCENT_PRESETS, 'accent_preset', allow_empty=True
        )
    if 'font_key' in payload:
        font_key = _validate_choice(payload.get('font_key'), ALLOWED_FONTS, 'font_key', allow_empty=True)

    UserAppearancePreference.objects.update_or_create(
        user=user,
        defaults={
            'mode': mode,
            'accent_preset': accent_preset,
            'font_key': font_key,
        },
    )
    invalidate_workspace_cache(workspace.id, domains=(DOMAIN_MEMBERS,))
    return serialize_theme_bundle(workspace, user)


def build_user_avatar_url(user, *, workspace=None, is_self: bool = False) -> str | None:
    """Return the avatar URL for a user when avatar_bytes is stored."""
    if user is None or not getattr(user, 'avatar_bytes', None):
        return None
    ts = int(user.avatar_updated_at.timestamp()) if getattr(user, 'avatar_updated_at', None) else 0
    if is_self or workspace is None:
        return f'/api/v1/account/avatar/?v={ts}' if ts else '/api/v1/account/avatar/'
    base = f'/api/v1/workspaces/{workspace.slug}/members/{user.id}/avatar/'
    return f'{base}?v={ts}' if ts else base


def upload_user_avatar(user, *, data: bytes) -> dict:
    """Validate and store a PNG/JPEG/WEBP personal profile avatar (SVG rejected)."""
    raw_bytes = bytes(data) if isinstance(data, (bytes, bytearray)) else b''
    if not raw_bytes:
        raise CrmDomainError('Avatar image file cannot be empty.', status_code=400)
    if len(raw_bytes) > MAX_LOGO_SIZE_BYTES:
        raise CrmDomainError('Avatar image exceeds the maximum allowed size of 2 MB.', status_code=400)

    detected_mime = _detect_image_mime(raw_bytes)
    if detected_mime is None:
        raise CrmDomainError(
            'Avatar must be a valid PNG, JPEG, or WEBP image. SVG and other formats are not accepted.',
            status_code=400,
        )

    now = timezone.now()
    with transaction.atomic():
        locked = User.objects.select_for_update(of=('self',)).select_related('workspace').get(pk=user.pk)
        had_avatar = bool(locked.avatar_bytes)
        locked.avatar_bytes = raw_bytes
        locked.avatar_content_type = detected_mime
        locked.avatar_updated_at = now
        locked.save(update_fields=['avatar_bytes', 'avatar_content_type', 'avatar_updated_at'])
        record_audit_event(
            workspace=locked.workspace,
            object_type='user',
            object_id=locked.id,
            record_label=locked.email,
            field_name='avatar',
            previous_value='present' if had_avatar else None,
            new_value=detected_mime,
            actor_user=locked,
            action=AuditLog.ACTION_UPDATE,
        )
        user.avatar_bytes = locked.avatar_bytes
        user.avatar_content_type = locked.avatar_content_type
        user.avatar_updated_at = locked.avatar_updated_at

    invalidate_workspace_cache(user.workspace_id, domains=(DOMAIN_MEMBERS,))
    avatar_url = build_user_avatar_url(user, is_self=True)
    return {
        'avatar_url': avatar_url,
        'user': {
            'id': user.id,
            'email': user.email,
            'timezone': user.timezone,
            'email_verified': bool(user.email_verified),
            'avatar_url': avatar_url,
        },
        'message': 'Profile photo updated.',
    }


def delete_user_avatar(user) -> dict:
    """Remove the signed-in user's personal profile avatar."""
    with transaction.atomic():
        locked = User.objects.select_for_update(of=('self',)).select_related('workspace').get(pk=user.pk)
        if locked.avatar_bytes:
            locked.avatar_bytes = None
            locked.avatar_content_type = ''
            locked.avatar_updated_at = None
            locked.save(update_fields=['avatar_bytes', 'avatar_content_type', 'avatar_updated_at'])
            record_audit_event(
                workspace=locked.workspace,
                object_type='user',
                object_id=locked.id,
                record_label=locked.email,
                field_name='avatar',
                previous_value='present',
                new_value=None,
                actor_user=locked,
                action=AuditLog.ACTION_DELETE,
            )
        user.avatar_bytes = None
        user.avatar_content_type = ''
        user.avatar_updated_at = None

    invalidate_workspace_cache(user.workspace_id, domains=(DOMAIN_MEMBERS,))
    return {
        'avatar_url': None,
        'user': {
            'id': user.id,
            'email': user.email,
            'timezone': user.timezone,
            'email_verified': bool(user.email_verified),
            'avatar_url': None,
        },
        'message': 'Profile photo removed.',
    }


def get_user_avatar_payload(user) -> tuple[bytes, str]:
    """Return (avatar_bytes, mime_type) for a user or raise 404 CrmDomainError."""
    if user is None or not getattr(user, 'avatar_bytes', None):
        raise CrmDomainError('No profile photo is set for this user.', status_code=404)
    return bytes(user.avatar_bytes), (user.avatar_content_type or 'image/png')


def build_demo_user_avatar_png(email: str, size: int = 32) -> bytes:
    """Generate a deterministic, lightweight 32x32 RGBA PNG avatar for a seeded user."""
    palette = (
        ((37, 99, 235, 255), (147, 197, 253, 255)),   # blue
        ((5, 150, 105, 255), (110, 231, 183, 255)),   # emerald
        ((79, 70, 229, 255), (165, 180, 252, 255)),   # indigo
        ((217, 119, 6, 255), (253, 230, 138, 255)),   # amber
        ((14, 165, 233, 255), (186, 230, 253, 255)),  # sky
        ((124, 58, 237, 255), (221, 214, 254, 255)),  # violet
    )
    digest = hashlib.sha256((email or 'user@demo.jojocrm.gh').encode('utf-8')).digest()
    bg, accent = palette[digest[0] % len(palette)]
    white = (255, 255, 255, 255)
    cx = (size - 1) / 2.0

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        body = ctype + data
        return struct.pack('!I', len(data)) + body + struct.pack('!I', zlib.crc32(body) & 0xFFFFFFFF)

    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            # Subtle avatar silhouette (head circle + shoulders arc) on tinted backdrop
            head_dist2 = (x - cx) ** 2 + (y - 11.0) ** 2
            shoulders_dist2 = (x - cx) ** 2 + (y - 29.0) ** 2
            if head_dist2 <= 25.0 or (y >= 19 and shoulders_dist2 <= 105.0):
                rgba = white
            elif (x + y) % 8 == 0:
                rgba = accent
            else:
                rgba = bg
            rows.extend(rgba)

    ihdr = struct.pack('!IIBBBBB', size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=9)
    return (
        b'\x89PNG\r\n\x1a\n'
        + _chunk(b'IHDR', ihdr)
        + _chunk(b'IDAT', idat)
        + _chunk(b'IEND', b'')
    )
