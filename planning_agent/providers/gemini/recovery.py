"""Gemini 오류 진단 및 재시도 힌트. 실제 재호출은 공통 복구 예산에서만 수행한다."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import re

from core.model_runtime import RetryBackoff


# 보수적인 자동 복구 대기 범위. 서버가 더 긴 대기를 요구하면 자동 재호출하지 않는다.
INITIAL_BACKOFF_SECONDS = 30.0
MAX_BACKOFF_SECONDS = 60.0
TRANSIENT_KINDS = frozenset({'server_transient', 'rate_limited_transient', 'connection'})

# 원문/인증정보/서버 본문을 로그로 유출하지 않고 알려진 상태 및 원인만 기록한다.
_RPC_STATUSES = frozenset({'CANCELLED', 'UNKNOWN', 'INVALID_ARGUMENT', 'DEADLINE_EXCEEDED',
    'NOT_FOUND', 'ALREADY_EXISTS', 'PERMISSION_DENIED', 'RESOURCE_EXHAUSTED',
    'FAILED_PRECONDITION', 'ABORTED', 'OUT_OF_RANGE', 'UNIMPLEMENTED', 'INTERNAL',
    'UNAVAILABLE', 'DATA_LOSS', 'UNAUTHENTICATED'})
_RPC_REASONS = frozenset({'RATE_LIMIT_EXCEEDED', 'QUOTA_EXCEEDED', 'BILLING_DISABLED',
    'BILLING_NOT_ACTIVE', 'API_KEY_INVALID', 'API_KEY_EXPIRED', 'API_KEY_SERVICE_BLOCKED',
    'API_KEY_HTTP_REFERRER_BLOCKED', 'API_KEY_IP_ADDRESS_BLOCKED', 'SERVICE_DISABLED',
    'ACCESS_TOKEN_EXPIRED', 'RESOURCE_EXHAUSTED', 'MODEL_CAPACITY_EXHAUSTED',
    'MODEL_OVERLOADED', 'SERVER_OVERLOADED', 'SERVICE_UNAVAILABLE'})
_MESSAGE_MARKERS = (
    ('high_demand', ('high demand', 'overload', 'temporarily unavailable', 'capacity')),
    ('billing_or_daily_quota', ('billing', 'daily quota', 'per day', 'credit balance')),
    ('quota_or_rate_limit', ('quota', 'rate limit', 'resource exhausted')),
    ('deadline_or_timeout', ('deadline', 'timeout', 'timed out')),
    ('invalid_request', ('invalid argument', 'invalid request', 'unsupported')),
    ('access_denied', ('permission denied', 'unauthenticated', 'api key')),
)


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        n = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return n if math.isfinite(n) and n >= 0 else None


def _header_delay(value):
    numeric = _number(value)
    if numeric is not None:
        return numeric
    if not isinstance(value, str) or len(value) > 128:
        return None
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            return None
        return max(0.0, (date - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def _rpc_body(exc):
    # google-genai APIError.details는 공개 오류 JSON 전체를 담는다.
    details = getattr(exc, 'details', None)
    if not isinstance(details, dict):
        return {}
    nested = details.get('error', details)
    return nested if isinstance(nested, dict) else {}


# Gemini API 오류에서 기록할 진단 정보를 추린다.
def api_error_diagnostics(exc, code, kind):
    body = _rpc_body(exc)
    status = getattr(exc, 'status', None) or body.get('status')
    status = status if isinstance(status, str) and status in _RPC_STATUSES else None
    message = getattr(exc, 'message', None) or body.get('message')
    message = message.lower() if isinstance(message, str) else ''
    marker = next((name for name, words in _MESSAGE_MARKERS if any(w in message for w in words)), None)
    response = getattr(exc, 'response', None)
    headers = getattr(response, 'headers', None)
    delays = []
    if hasattr(headers, 'get'):
        header = headers.get('retry-after')
        if header is None:
            header = headers.get('Retry-After')
        delay = _header_delay(header)
        if delay is not None:
            delays.append(delay)
    reasons = set()
    detail_types = set()
    quota_scopes = set()
    details = body.get('details')
    if isinstance(details, list):
        for detail in details:
            if not isinstance(detail, dict):
                continue
            detail_type = detail.get('@type')
            if detail_type == 'type.googleapis.com/google.rpc.RetryInfo':
                detail_types.add('RetryInfo')
                value = detail.get('retryDelay')
                if isinstance(value, str) and len(value) <= 32 and re.fullmatch(r'[0-9]+(?:\.[0-9]+)?s', value):
                    delay = _number(value[:-1])
                    if delay is not None:
                        delays.append(delay)
            elif detail_type == 'type.googleapis.com/google.rpc.ErrorInfo':
                detail_types.add('ErrorInfo')
                reason = detail.get('reason')
                if isinstance(reason, str) and reason in _RPC_REASONS:
                    reasons.add(reason)
            elif detail_type == 'type.googleapis.com/google.rpc.QuotaFailure':
                detail_types.add('QuotaFailure')
                # 구조화 quota ID/metric에서 차원만 분류한다. 프로젝트/모델/원문 값은 기록하지 않는다.
                for violation in detail.get('violations', []) if isinstance(detail.get('violations'), list) else []:
                    if not isinstance(violation, dict):
                        continue
                    for key in ('quotaId', 'quotaMetric', 'quota_id', 'quota_metric'):
                        value = violation.get(key)
                        if not isinstance(value, str) or len(value) > 512:
                            continue
                        normalized = re.sub(r'[^a-z0-9]', '', value.lower())
                        if 'perday' in normalized or 'daily' in normalized:
                            quota_scopes.add('daily')
                        if 'perminute' in normalized:
                            quota_scopes.add('minute')
    retry_after = max(delays) if delays else None
    if 'daily' in quota_scopes or any(word in message for word in ('daily quota', 'per day', 'per-day')):
        quota_scope = 'daily'
    elif 'minute' in quota_scopes:
        quota_scope = 'minute'
    else:
        quota_scope = None
    return dict(http_status=code, provider_status=status, provider_error_category=marker,
                provider_error_reasons=sorted(reasons), provider_detail_types=sorted(detail_types),
                retry_after_seconds=retry_after, quota_scope=quota_scope, exception_type=type(exc).__name__,
                retryable=kind in TRANSIENT_KINDS)


# 재시도 오류에 다음 호출 대기 정보를 연결한다.
def attach_retry_backoff(error, diagnostics):
    if error.kind in TRANSIENT_KINDS:
        error.retry_backoff = RetryBackoff(INITIAL_BACKOFF_SECONDS, MAX_BACKOFF_SECONDS,
                                           diagnostics['retry_after_seconds'])
        error.separate_transport_recovery = True
    return error


def is_native_schema_rejection(exc, diagnostics):
    """명확한 HTTP 400 Schema 거부만 기존 JSON 유도 방식으로 대체할 수 있다."""
    if diagnostics.get('http_status') != 400:
        return False
    body = _rpc_body(exc)
    message = getattr(exc, 'message', None) or body.get('message')
    if not isinstance(message, str):
        return False
    message = message.lower()[:16384]
    field = any(name in message for name in ('response_json_schema', 'responsejsonschema',
        'response_schema', 'responseschema', 'response schema', 'json schema'))
    reason = any(word in message for word in ('not supported', 'unsupported', 'invalid',
        'too many', 'too complex', 'too large', 'constraint', 'not allowed', 'exceed',
        'unknown field', 'unknown name', 'unrecognized', 'not available'))
    compiler = 'schema' in message and any(word in message for word in (
        'too many states', 'schema complexity', 'schema is too complex', 'schema is too large'))
    return (field and reason) or compiler
