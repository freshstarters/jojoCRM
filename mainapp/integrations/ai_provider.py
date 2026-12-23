"""External AI model-provider client for Jojo on-demand assists (S7.1).

Strictly fails closed when AI_PROVIDER, AI_API_KEY, or AI_MODEL is missing or unsupported.
Never logs or leaks API keys in URLs, responses, or error messages.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from django.conf import settings

SUPPORTED_PROVIDERS: dict[str, str] = {
    'gemini': 'Google Gemini',
}


class AIProviderError(Exception):
    """Base exception for AI provider integration errors."""

    status_code = 502

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class AIProviderNotConfiguredError(AIProviderError):
    """Raised when AI provider credentials or model config are missing (fail closed)."""

    status_code = 503


def _clean_setting(name: str, default: str = '') -> str:
    return str(getattr(settings, name, default) or '').strip()


def _get_timeout() -> float:
    try:
        return max(5.0, float(getattr(settings, 'AI_HTTP_TIMEOUT', 30.0) or 30.0))
    except (TypeError, ValueError):
        return 30.0


def get_ai_provider_metadata() -> dict[str, Any]:
    """Return safe, public metadata about the configured AI provider (never includes secrets)."""
    provider = _clean_setting('AI_PROVIDER').lower()
    api_key = _clean_setting('AI_API_KEY')
    model = _clean_setting('AI_MODEL')
    supported = provider in SUPPORTED_PROVIDERS
    configured = bool(supported and api_key and model)
    return {
        'configured': configured,
        'provider': provider if supported else '',
        'provider_display_name': SUPPORTED_PROVIDERS.get(provider, ''),
        'model': model if configured else (model if supported else ''),
    }


def ensure_ai_provider_configured() -> tuple[str, str, str]:
    """Validate required AI settings and return (provider, api_key, model) or raise 503."""
    provider = _clean_setting('AI_PROVIDER').lower()
    api_key = _clean_setting('AI_API_KEY')
    model = _clean_setting('AI_MODEL')
    if not provider or not api_key or not model:
        raise AIProviderNotConfiguredError(
            'Jojo AI is not configured. Contact the platform administrator.'
        )
    if provider not in SUPPORTED_PROVIDERS:
        raise AIProviderNotConfiguredError(
            f'Unsupported AI provider "{provider}". Contact the platform administrator.'
        )
    return provider, api_key, model


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or '').strip()
    if not text:
        raise AIProviderError('AI provider returned an empty response.')
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # Strip optional markdown code fences if a model wraps JSON output
        fenced = re.sub(r'^```(?:json)?\s*|\s*```$', '', text, flags=re.IGNORECASE | re.DOTALL).strip()
        try:
            parsed = json.loads(fenced)
        except json.JSONDecodeError as exc:
            raise AIProviderError('AI provider returned invalid JSON output.') from exc
    if not isinstance(parsed, dict):
        raise AIProviderError('AI provider did not return a JSON object.')
    return parsed


def _parse_gemini_error(raw_body: str, status_code: int) -> str:
    try:
        parsed = json.loads(raw_body) if raw_body else {}
    except json.JSONDecodeError:
        parsed = {}
    if isinstance(parsed, dict):
        err = parsed.get('error')
        if isinstance(err, dict):
            msg = str(err.get('message') or '').strip()
            if msg:
                # Avoid leaking any accidental credential echo
                return msg[:300]
    return f'AI provider returned HTTP {status_code}.'


def _call_gemini_structured_json(
    *,
    api_key: str,
    model: str,
    system_instruction: str,
    user_payload: dict[str, Any],
    temperature: float,
    max_output_tokens: int,
) -> dict[str, Any]:
    base_url = _clean_setting(
        'AI_GEMINI_BASE_URL',
        'https://generativelanguage.googleapis.com',
    ).rstrip('/')
    encoded_model = urllib.parse.quote(model, safe='-_.')
    endpoint = f'{base_url}/v1beta/models/{encoded_model}:generateContent'

    body: dict[str, Any] = {
        'system_instruction': {
            'parts': [{'text': system_instruction}],
        },
        'contents': [
            {
                'role': 'user',
                'parts': [{'text': json.dumps(user_payload, ensure_ascii=False, default=str)}],
            }
        ],
        'generationConfig': {
            'temperature': float(temperature),
            'maxOutputTokens': int(max_output_tokens),
            'responseMimeType': 'application/json',
        },
    }

    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
        headers={
            'Content-Type': 'application/json',
            'x-goog-api-key': api_key,
        },
        method='POST',
    )

    try:
        with urllib.request.urlopen(req, timeout=_get_timeout()) as resp:
            raw_resp = resp.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as exc:
        raw_err = exc.read().decode('utf-8', errors='replace') if exc.fp else ''
        raise AIProviderError(_parse_gemini_error(raw_err, exc.code), status_code=502) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AIProviderError(
            'Could not reach the configured AI provider. Please try again.'
        ) from exc

    try:
        parsed = json.loads(raw_resp)
    except json.JSONDecodeError as exc:
        raise AIProviderError('AI provider returned a malformed response payload.') from exc

    candidates = parsed.get('candidates') if isinstance(parsed, dict) else None
    if not isinstance(candidates, list) or not candidates:
        block_reason = ''
        if isinstance(parsed, dict) and isinstance(parsed.get('promptFeedback'), dict):
            block_reason = str(parsed['promptFeedback'].get('blockReason') or '').strip()
        if block_reason:
            raise AIProviderError(f'AI request was blocked ({block_reason}).')
        raise AIProviderError('AI provider returned no completion candidates.')

    first = candidates[0] if isinstance(candidates[0], dict) else {}
    content = first.get('content') if isinstance(first.get('content'), dict) else {}
    parts = content.get('parts') if isinstance(content.get('parts'), list) else []
    text_chunks = [
        str(part.get('text') or '')
        for part in parts
        if isinstance(part, dict) and part.get('text')
    ]
    data = _extract_json_object('\n'.join(text_chunks))

    usage_meta = parsed.get('usageMetadata') if isinstance(parsed, dict) else {}
    usage = {
        'prompt_tokens': int(usage_meta.get('promptTokenCount') or 0)
        if isinstance(usage_meta, dict)
        else 0,
        'completion_tokens': int(usage_meta.get('candidatesTokenCount') or 0)
        if isinstance(usage_meta, dict)
        else 0,
        'total_tokens': int(usage_meta.get('totalTokenCount') or 0)
        if isinstance(usage_meta, dict)
        else 0,
    }
    return {
        'data': data,
        'usage': usage,
        'provider': 'gemini',
        'model': model,
    }


def generate_structured_json(
    *,
    system_instruction: str,
    user_payload: dict[str, Any],
    temperature: float = 0.2,
    max_output_tokens: int = 2048,
) -> dict[str, Any]:
    """Call the configured AI provider and return a parsed JSON object result."""
    provider, api_key, model = ensure_ai_provider_configured()
    if provider == 'gemini':
        return _call_gemini_structured_json(
            api_key=api_key,
            model=model,
            system_instruction=system_instruction,
            user_payload=user_payload,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
        )
    raise AIProviderNotConfiguredError(
        f'Unsupported AI provider "{provider}". Contact the platform administrator.'
    )
