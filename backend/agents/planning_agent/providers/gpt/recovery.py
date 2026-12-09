"""OpenAI error mapping and bounded identical-request recovery.
Only allow-listed diagnostic codes and retry metadata are persisted, not the
provider's raw message/body (which can contain input or identifiers).
"""
from collections.abc import Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import re

from core.model_runtime import ModelError, RetryBackoff

_TRANSIENT = frozenset({'connection', 'rate_limited_transient', 'server_transient'})
_QUOTA_CODES = frozenset({'insufficient_quota', 'billing_hard_limit_reached',
    'billing_not_active', 'billing_disabled', 'usage_limit_reached', 'quota_exceeded'})
_KNOWN_CODES = _QUOTA_CODES | frozenset({'rate_limit_exceeded', 'invalid_api_key',
    'model_not_found', 'invalid_json_schema', 'invalid_request_error',
    'invalid_value', 'unsupported_value', 'server_error', 'context_length_exceeded',
    'insufficient_permissions', 'permission_denied', 'invalid_request', 'overloaded'})
_CONNECTION_NAMES = frozenset({'APIConnectionError', 'APITimeoutError', 'ConnectError',
    'ReadTimeout', 'ConnectTimeout', 'RemoteProtocolError', 'PoolTimeout', 'WriteTimeout'})


def _body(exc):
    body = getattr(exc, 'body', None)
    if not isinstance(body, Mapping):
        return {}
    nested = body.get('error')
    return nested if isinstance(nested, Mapping) else body


def _headers(exc):
    headers = getattr(getattr(exc, 'response', None), 'headers', None)
    if headers is None:
        headers = getattr(exc, 'headers', None)
    try:
        return {str(k).lower(): str(v) for k, v in headers.items()}
    except (AttributeError, TypeError, ValueError):
        return {}


def _number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _duration(value):
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if not text or not re.fullmatch(r'(?:\d+(?:\.\d+)?(?:ms|d|h|m|s))+', text):
        return None
    parts = re.findall(r'(\d+(?:\.\d+)?)(ms|d|h|m|s)', text)
    return _number(sum(float(amount)*{'ms':.001,'s':1,'m':60,'h':3600,'d':86400}[unit] for amount,unit in parts))


def retry_delay(headers, *, limited=False):
    waits = []
    value = _number(headers.get('retry-after-ms'))
    if value is not None:
        waits.append(value / 1000)
    value = _number(headers.get('retry-after'))
    if value is None and headers.get('retry-after'):
        try:
            dt = parsedate_to_datetime(headers['retry-after'])
            if dt.tzinfo is not None:
                value = max(0.0, (dt-datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            pass
    if value is not None:
        waits.append(value)
    if limited:
        for axis in ('requests', 'tokens'):
            remaining = _number(headers.get('x-ratelimit-remaining-'+axis))
            if remaining == 0:
                value = _duration(headers.get('x-ratelimit-reset-'+axis))
                if value is not None:
                    waits.append(value)
    return max(waits) if waits else None


def _known(value):
    return value if isinstance(value, str) and value in _KNOWN_CODES else None


def classify_api_error(exc):
    status = getattr(exc, 'status_code', None)
    if type(status) is not int:
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
    if type(status) is not int:
        status = None
    body = _body(exc)
    code = _known(body.get('code')) or _known(getattr(exc, 'code', None))
    error_type = _known(body.get('type')) or _known(getattr(exc, 'type', None))
    headers = _headers(exc)
    delay = retry_delay(headers, limited=status == 429)
    message = body.get('message')
    # Only classify an explicit quota phrase; never log the message itself.
    message = message.lower()[:16000] if isinstance(message, str) else ''
    daily = bool(re.search(r'\b(?:requests|tokens) per day\b|\b(?:rpd|tpd)\b', message))
    quota = code in _QUOTA_CODES or error_type in _QUOTA_CODES
    if status in (401, 403):
        kind = 'authentication'
    elif status == 429:
        kind = 'quota_exhausted' if quota or daily else 'rate_limited_transient'
    elif status == 408 or (status is None and (isinstance(exc, (ConnectionError, TimeoutError))
                    or type(exc).__name__ in _CONNECTION_NAMES)):
        kind = 'connection'
    elif status == 409 or (status is not None and 500 <= status < 600):
        kind = 'server_transient'
    else:
        kind = 'request_rejected'
    reason = {
        'authentication': 'OpenAI API Key와 프로젝트 접근 권한을 확인해 줘.',
        'quota_exhausted': 'OpenAI API 크레딧, 사용 한도 또는 결제 상태를 확인해 줘.',
        'rate_limited_transient': 'OpenAI API 요청 또는 토큰 한도에 도달했어.',
        'connection': 'OpenAI API 연결 또는 응답 대기 중 문제가 발생했어.',
        'server_transient': 'OpenAI 서버가 일시적으로 요청을 처리하지 못했어.',
        'request_rejected': '모델 ID와 요청 설정, SDK 지원 여부를 확인해 줘.',
    }[kind]
    error = ModelError(f'OpenAI API 요청 실패 ({status if status is not None else kind}). {reason}', kind=kind)
    automatic = kind in _TRANSIENT and headers.get('x-should-retry', '').lower() != 'false'
    error.provider_diagnostics = dict(http_status=status, provider_error_code=code,
        provider_error_type=error_type, quota_scope=('daily' if daily and status == 429 else
        'billing_or_usage' if quota and status == 429 else 'rate' if status == 429 else None),
        retry_after_seconds=delay, retryable=automatic)
    if kind in _TRANSIENT:
        # Separate transport failures from semantic budget, even if provider says not to retry.
        error.separate_transport_recovery = True
        if automatic:
            error.retry_backoff = RetryBackoff(30.0, 60.0, delay)
    if kind == 'quota_exhausted':
        error.pause_initial_resume = True
    return error


def is_native_schema_rejection(exc, error):
    if error.provider_diagnostics['http_status'] != 400:
        return False
    body = _body(exc)
    param = body.get('param') or getattr(exc, 'param', None)
    code = body.get('code') or getattr(exc, 'code', None)
    message = body.get('message') or getattr(exc, 'message', None)
    message = message.lower()[:16000] if isinstance(message, str) else ''
    schema_param = isinstance(param, str) and (param == 'text.format' or param.startswith('text.format.schema'))
    if code == 'invalid_json_schema':
        return True
    schema_word = 'schema' in message or 'structured output' in message
    invalid_word = any(word in message for word in ('invalid', 'unsupported', 'not supported', 'too complex', 'too many', 'too large', 'required', 'additionalproperties'))
    return bool(schema_param and schema_word and invalid_word)
