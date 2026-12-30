"""Public marketing website contact inquiry validation, persistence & email dispatch (S8.5)."""

from __future__ import annotations

import logging
import secrets
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from ..catalog import BUSINESS_TYPES_BY_KEY
from ..models import ContactInquiry
from .email_service import EmailDeliveryError, send_contact_inquiry_email

logger = logging.getLogger(__name__)

MIN_MESSAGE_LENGTH = 10
MAX_MESSAGE_LENGTH = 4000
MAX_NAME_LENGTH = 150
MAX_COMPANY_LENGTH = 200
MAX_PHONE_LENGTH = 40

VALID_TOPICS = {choice[0] for choice in ContactInquiry.TOPIC_CHOICES}

TEAM_SIZE_OPTIONS: tuple[tuple[str, str], ...] = (
    ('1-5', '1–5 team members (minimum seat floor)'),
    ('6-15', '6–15 team members'),
    ('16-50', '16–50 team members'),
    ('51-150', '51–150 team members'),
    ('151+', '151+ team members'),
)
VALID_TEAM_SIZES = {opt[0] for opt in TEAM_SIZE_OPTIONS}


class ContactInquiryError(Exception):
    """Domain validation or throttling error for public contact submissions."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        field_errors: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.field_errors = field_errors or {}


def get_public_contact_config() -> dict[str, Any]:
    """Return safe public metadata for the /contact screen.

    Never exposes private CONTACT_INQUIRY_RECIPIENT_EMAIL. Only exposes
    PUBLIC_SUPPORT_EMAIL if explicitly configured for public display.
    """
    public_email = str(getattr(settings, 'PUBLIC_SUPPORT_EMAIL', '') or '').strip()
    return {
        'public_support_email': public_email or None,
        'topics': [
            {'value': key, 'label': label}
            for key, label in ContactInquiry.TOPIC_CHOICES
        ],
        'team_sizes': [
            {'value': key, 'label': label}
            for key, label in TEAM_SIZE_OPTIONS
        ],
    }


def _clean_text(value: Any) -> str:
    if value is None:
        return ''
    if not isinstance(value, str):
        return str(value).strip()
    return value.strip()


def _enforce_contact_rate_limit(client_ip: str) -> None:
    limit = int(getattr(settings, 'CONTACT_INQUIRY_RATE_LIMIT_PER_WINDOW', 5) or 5)
    window_seconds = int(
        getattr(settings, 'CONTACT_INQUIRY_RATE_LIMIT_WINDOW_SECONDS', 900) or 900
    )
    key_ip = (client_ip or 'unknown').strip()[:64]
    cache_key = f'public_contact_rate:{key_ip}'
    try:
        current = cache.get(cache_key)
        if current is None:
            cache.set(cache_key, 1, timeout=window_seconds)
            return
        count = int(current)
        if count >= limit:
            raise ContactInquiryError(
                'Too many contact inquiries from this connection. Please wait a few minutes and try again.',
                status_code=429,
            )
        try:
            cache.incr(cache_key)
        except Exception:
            cache.set(cache_key, count + 1, timeout=window_seconds)
    except ContactInquiryError:
        raise
    except Exception:
        # Never crash public contact form if cache backend is transiently unreachable.
        logger.warning('Contact inquiry rate-limit cache check failed; proceeding.', exc_info=True)


def _generate_reference_code() -> str:
    for _ in range(8):
        candidate = f'INQ-{secrets.token_hex(4).upper()}'
        if not ContactInquiry.objects.filter(reference_code=candidate).exists():
            return candidate
    return f'INQ-{secrets.token_hex(6).upper()}'


def submit_contact_inquiry(client_ip: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate, persist, and optionally email a public /contact inquiry."""
    if not isinstance(payload, dict):
        raise ContactInquiryError('Invalid JSON body.', status_code=400)

    # Honeypot anti-spam trap: silently accept without saving or dispatching email.
    honeypot = _clean_text(payload.get('website'))
    if honeypot:
        return {
            'recorded': True,
            'reference_code': 'INQ-RECEIVED',
            'email_dispatched': False,
            'message': 'Thank you. Your inquiry has been received.',
        }

    field_errors: dict[str, str] = {}

    full_name = _clean_text(payload.get('full_name'))
    email = _clean_text(payload.get('email')).lower()
    company_name = _clean_text(payload.get('company_name'))
    phone = _clean_text(payload.get('phone'))
    business_type = _clean_text(payload.get('business_type'))
    team_size = _clean_text(payload.get('team_size'))
    topic = _clean_text(payload.get('topic'))
    message = _clean_text(payload.get('message'))

    if not full_name:
        field_errors['full_name'] = 'Enter your full name.'
    elif len(full_name) < 2:
        field_errors['full_name'] = 'Full name must be at least 2 characters.'
    elif len(full_name) > MAX_NAME_LENGTH:
        field_errors['full_name'] = f'Full name cannot exceed {MAX_NAME_LENGTH} characters.'

    if not email:
        field_errors['email'] = 'Enter your work email address.'
    elif len(email) > 254:
        field_errors['email'] = 'Email address is too long.'
    else:
        try:
            validate_email(email)
        except ValidationError:
            field_errors['email'] = 'Enter a valid email address.'

    if not topic:
        field_errors['topic'] = 'Choose an inquiry topic.'
    elif topic not in VALID_TOPICS:
        field_errors['topic'] = 'Choose a valid inquiry topic.'

    if not message:
        field_errors['message'] = 'Enter a message describing how we can help.'
    elif len(message) < MIN_MESSAGE_LENGTH:
        field_errors['message'] = (
            f'Please provide at least {MIN_MESSAGE_LENGTH} characters so our team can assist.'
        )
    elif len(message) > MAX_MESSAGE_LENGTH:
        field_errors['message'] = f'Message cannot exceed {MAX_MESSAGE_LENGTH} characters.'

    if company_name and len(company_name) > MAX_COMPANY_LENGTH:
        field_errors['company_name'] = f'Company name cannot exceed {MAX_COMPANY_LENGTH} characters.'

    if phone and len(phone) > MAX_PHONE_LENGTH:
        field_errors['phone'] = f'Phone number cannot exceed {MAX_PHONE_LENGTH} characters.'

    if business_type and business_type not in BUSINESS_TYPES_BY_KEY:
        field_errors['business_type'] = 'Choose a valid business type from the catalog.'

    if team_size and team_size not in VALID_TEAM_SIZES:
        field_errors['team_size'] = 'Choose a valid team size range.'

    if field_errors:
        raise ContactInquiryError(
            'Please fix the highlighted fields before submitting your inquiry.',
            status_code=400,
            field_errors=field_errors,
        )

    _enforce_contact_rate_limit(client_ip)

    inquiry = ContactInquiry.objects.create(
        reference_code=_generate_reference_code(),
        full_name=full_name,
        email=email,
        company_name=company_name,
        phone=phone,
        business_type=business_type,
        team_size=team_size,
        topic=topic,
        message=message,
        source_ip=(client_ip or '')[:64],
        email_dispatched=False,
        email_dispatch_status=ContactInquiry.DISPATCH_SKIPPED_UNCONFIGURED,
    )

    recipient_email = str(
        getattr(settings, 'CONTACT_INQUIRY_RECIPIENT_EMAIL', '') or ''
    ).strip()

    if recipient_email:
        try:
            send_contact_inquiry_email(inquiry, recipient_email)
            inquiry.email_dispatched = True
            inquiry.email_dispatch_status = ContactInquiry.DISPATCH_SENT
            inquiry.email_dispatch_error = ''
            inquiry.save(
                update_fields=[
                    'email_dispatched',
                    'email_dispatch_status',
                    'email_dispatch_error',
                ]
            )
        except EmailDeliveryError as exc:
            logger.warning(
                'Contact inquiry %s recorded in DB, but email forwarding failed closed: %s',
                inquiry.reference_code,
                exc,
            )
            inquiry.email_dispatched = False
            inquiry.email_dispatch_status = ContactInquiry.DISPATCH_FAILED
            inquiry.email_dispatch_error = str(exc)[:500]
            inquiry.save(
                update_fields=[
                    'email_dispatched',
                    'email_dispatch_status',
                    'email_dispatch_error',
                ]
            )

    return {
        'recorded': True,
        'reference_code': inquiry.reference_code,
        'topic': inquiry.topic,
        'email_dispatched': inquiry.email_dispatched,
        'created_at': inquiry.created_at.isoformat(),
        'message': (
            f'Thank you, {inquiry.full_name}. Your inquiry has been recorded under reference '
            f'{inquiry.reference_code}.'
        ),
    }
