# 모델 응답을 검증하고 작업 전체가 공유하는 복구 예산 안에서 실패 단계를 재시도한다.


from copy import deepcopy
from dataclasses import dataclass, field
from contextvars import ContextVar
from time import sleep
from random import uniform
import re
import unicodedata
from pydantic import ValidationError

MAX_EXTRA_ATTEMPTS = 5
MAX_STAGE_ATTEMPTS = 2
MAX_REVIEW_RECOVERIES = 3
MAX_CORRECTION_RESPONSE_RECOVERIES = 2
# 명시적으로 전송 복구를 지원하는 Provider에 한해 별도 예산을 사용한다.
MAX_TRANSPORT_RETRIES = 4
MAX_STAGE_TRANSPORT_RETRIES = 2
RETRYABLE_KINDS = frozenset({'connection', 'server_transient', 'response_schema', 'candidate_validation', 'rate_limited_transient', 'response_length', 'provider_schema_complexity'})


# 응답 복구와 실제 의미 교정은 같은 오류 분류를 사용한다.
def recovery_pool(kind, *, review_recovery=False, correction_response_recovery=False):
    if kind in ('candidate_validation', 'response_schema'):
        if correction_response_recovery:
            return 'correction_response_remaining'
        if review_recovery:
            return 'review_remaining'
    return 'remaining'


# 모델 오류의 종류와 세부 검증 이슈를 보존하는 예외 자료형이다.
GPT_USAGE_BUDGET_EXHAUSTED = 'gpt_usage_budget_exhausted'


# 모델 호출 실패의 종류와 검증 오류 정보를 담는다.
class ModelError(RuntimeError):
    # 모델 실패의 종류와 복구 가능한 검증 오류를 기록한다.
    def __init__(self, message: str, *, kind: str = 'unknown', issues=()):
        super().__init__(message)
        self.kind = kind
        self.issues = tuple(issues)


# 공급자가 명시적으로 선택한 전송 오류에만 적용되는 대기 정책.
# 실제 호출 횟수의 제한과 대기 시간은 복구 범위에서 관리한다.
@dataclass(frozen=True)
class RetryBackoff:
    initial_seconds: float
    max_seconds: float
    retry_after_seconds: float | None = None

    # 서버가 지정한 대기 시간과 재시도 기본 대기 시간을 정리한다.
    def delay(self, failed_attempt):
        # Equal jitter: 첫 지연은 initial_seconds의 절반~전체, 이후 지수 증가.
        if self.retry_after_seconds is not None and self.retry_after_seconds > self.max_seconds:
            return None  # 서버의 최소 대기 시간을 지킬 수 없으면 자동 재호출하지 않는다.
        ceiling = min(self.max_seconds, self.initial_seconds * 2 ** (failed_attempt - 1))
        return max(uniform(ceiling / 2, ceiling), self.retry_after_seconds or 0.0)


# 한 요청의 모든 모델 단계가 공유하는 남은 복구 횟수와 전송 대안을 관리한다.
@dataclass
class RecoveryBudget:
    remaining: int = MAX_EXTRA_ATTEMPTS
    provider_fallbacks: set[tuple[str, str]] = field(default_factory=set, repr=False)
    transport_remaining: int = MAX_TRANSPORT_RETRIES
    # 독립 검토로 확인한 최종 완료 기준 누락만 한 번 더 확인한다.
    final_completion_repair_used: bool = False
    # 검토 응답 복구는 명시적으로 사용하도록 설정하고 요청 전체에서 횟수를 제한한다.
    review_remaining: int | None = None
    correction_response_remaining: int | None = None

    # 전체 복구 예산에 맞춰 단계별 재시도 예산을 초기화한다.
    def __post_init__(self):
        # 일반 복구 예산이 없으면 응답 복구 예산도 기본값이 0이다. 전송 복구 예산은 별도로 관리한다.
        if self.review_remaining is None:
            self.review_remaining = MAX_REVIEW_RECOVERIES if self.remaining > 0 else 0
        if self.correction_response_remaining is None:
            self.correction_response_remaining = MAX_CORRECTION_RESPONSE_RECOVERIES if self.remaining > 0 else 0


# 모델 전송 재시도에 적용할 복구 범위를 관리한다.
@dataclass
class TransportRecoveryScope:
    stage: str
    budget: RecoveryBudget
    trace: object = None
    attempt: int = 1
    retries: int = 0

    # 재시도 정책에 따라 요청을 보내기 전에 대기한다.
    def wait_before_retry(self, error):
        backoff = getattr(error, 'retry_backoff', None)
        if not isinstance(backoff, RetryBackoff) or not getattr(error, 'separate_transport_recovery', False):
            return False
        if getattr(error, 'failed_stage', self.stage) != self.stage:
            return False
        if self.trace:
            self.trace('model_transport_failure', {'stage': self.stage, 'attempt': self.attempt,
                'kind': error.kind, 'transport_retries': self.retries,
                'transport_budget_remaining': self.budget.transport_remaining})
        if self.retries >= MAX_STAGE_TRANSPORT_RETRIES or self.budget.transport_remaining <= 0:
            if self.trace:
                self.trace('model_transport_exhausted', {'stage': self.stage, 'kind': error.kind,
                    'transport_retries': self.retries, 'transport_budget_remaining': self.budget.transport_remaining})
            return False
        delay = backoff.delay(self.retries + 1)
        if delay is None:
            if self.trace:
                self.trace('model_retry_deferred', {'stage': self.stage, 'kind': error.kind, 'attempt': self.attempt,
                    'retry_after_seconds': backoff.retry_after_seconds, 'max_wait_seconds': backoff.max_seconds})
            return False
        self.retries += 1
        self.budget.transport_remaining -= 1
        if self.trace:
            self.trace('model_retry_backoff', {'stage': self.stage, 'kind': error.kind,
                'seconds': delay, 'next_attempt': self.attempt, 'retry_type': 'transport',
                'transport_retries': self.retries, 'transport_budget_remaining': self.budget.transport_remaining,
                'retry_budget_remaining': self.budget.remaining})
        sleep(delay)
        return True


_active_budget = ContextVar("planning_model_budget", default=None)
_active_transport = ContextVar("planning_transport_scope", default=None)


# 현재 요청이 공유하는 전송 복구 범위를 가져온다.
def current_transport_scope():
    return _active_transport.get()

# 현재 실행 문맥에서 공유 중인 복구 예산을 반환한다.
def current_recovery_budget():
    return _active_budget.get()


# 오류 주소와 공백 표기만 정리하며 서로 다른 대상·값의 의미 오류는 합치지 않는다.
def recovery_issue_signature(issues):
    result = set()
    for issue in issues:
        normalized = ' '.join(unicodedata.normalize('NFKC', str(issue)).split())
        match = re.fullmatch(r'((?:turn_coverage:|source_coverage:)?coverage_unrepresented_target:[A-Za-z_][\w.]*(@[^:\s]+)?):.*', normalized)
        if match:
            normalized = match.group(1)
        result.add(normalized.rstrip(' .。'))
    return tuple(sorted(result))


# 모델 응답이 실제 작업의 구조화 스키마와 맞는지 확인한다.
def validated_model_response(value, schema):
    if not isinstance(value, schema):
        raise ModelError('모델 응답이 작업의 스키마와 일치하지 않아.', kind='response_schema')
    try:
        schema.model_validate(value.model_dump(warnings=False), strict=True)
    except ValidationError as exc:
        raise ModelError('모델 응답의 필드 또는 자료형이 올바르지 않아.', kind='response_schema') from exc
    return value


# 재시도 가능한 모델 오류와 중단해야 하는 오류를 구분한다.
def model_error_kind(exc):
    if isinstance(exc, ModelError):
        return exc.kind
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return 'connection'
    if isinstance(exc, ValidationError):
        return 'response_schema'
    return 'unexpected'


# 모델 작업 하나를 실행한다. 실패한 작업만 공유 예산 안에서 다시 요청한다.
def run_model_stage(model, payload, schema, stage, *, trace=None, budget=None, check=None, preserve_rejected=False, retry_reserve=None, review_recovery=False, correction_response_recovery=False):
    from core.planning_schema import RecoveryIssue
    from core.response_normalization import normalize_model_response
    budget = budget if budget is not None else RecoveryBudget()
    feedback = None
    retry_delay = None
    seen_failures = set()
    seen_transport = set()
    length_recovered = False
    last_rejected = None
    last_candidate_issues = None
    retry_pool = "remaining"
    transport_scope = TransportRecoveryScope(stage, budget, trace)
    limit = 1 + MAX_EXTRA_ATTEMPTS
    for attempt in range(1, limit + 1):
        arguments = deepcopy(payload)
        if feedback is not None:
            setattr(budget, retry_pool, getattr(budget, retry_pool) - 1)
            if retry_delay is not None:
                if trace:
                    trace('model_retry_backoff', {'stage': stage, 'kind': kind, 'seconds': retry_delay, 'next_attempt': attempt})
                sleep(retry_delay)
            elif kind == 'rate_limited_transient':
                delay = max(1.0, min(10.0, getattr(error, 'retry_after', 1.0)))
                if trace:
                    trace('model_rate_limit_backoff', {'stage': stage, 'seconds': delay})
                sleep(delay)
            arguments['recovery_feedback'] = deepcopy(feedback)
        if trace:
            trace('model_stage_attempt', {'stage': stage, 'attempt': attempt, 'retry_budget_remaining': budget.remaining, **({'review_retry_remaining': budget.review_remaining} if review_recovery else {}), **({'correction_response_retry_remaining': budget.correction_response_remaining} if correction_response_recovery else {})})
        candidate = None
        rejected = None
        try:
            token = _active_budget.set(budget)
            transport_scope.attempt = attempt
            transport_token = _active_transport.set(transport_scope)
            try:
                response = validated_model_response(model(arguments), schema)
            finally:
                _active_transport.reset(transport_token)
                _active_budget.reset(token)
            normalized = normalize_model_response(response)
            # 그대로 전달하는 응답은 위에서 엄격한 스키마 검사를 마쳤다.
            candidate = response if normalized is response else validated_model_response(normalized, schema)
            if trace:
                trace('graph_node', {'node': 'validate_' + stage, 'status': 'start'})
            issues = check(candidate) if check else []
            if issues:
                raise ModelError('모델이 제안한 변경안의 검증에 실패했어.', kind='candidate_validation', issues=issues)
        except Exception as exc:
            error = exc
            kind = model_error_kind(exc)
            origin = getattr(exc, 'failed_stage', stage)
            issues = list(getattr(exc, 'issues', ())) or [kind]
            rejected = candidate
            if trace:
                trace('model_stage_failure', {'stage': stage, 'failed_stage': origin, 'attempt': attempt, 'kind': kind, 'issues': issues})
                trace('recovery_issues', {'issues': [RecoveryIssue(stage=origin, code=kind, retryable=kind in RETRYABLE_KINDS, detail=message).model_dump() for message in issues]})
                if rejected is not None:
                    trace('model_stage_rejected_response', {'stage': stage, 'attempt': attempt, 'response': rejected.model_dump(mode='json')})
        else:
            if trace:
                trace('model_stage_success', {'stage': stage, 'attempt': attempt})
            return candidate

        if rejected is not None and kind == 'candidate_validation' and origin == stage:
            last_rejected = rejected.model_dump(mode='json')
            last_candidate_issues = list(issues)
            seen_transport.clear()
        if kind == 'response_length' and origin == stage:
            length_recovered = True
        if kind == 'candidate_validation':
            signature = (kind, recovery_issue_signature(issues))
            repeated = signature in seen_failures
            seen_failures.add(signature)
        else:
            repeated = kind in seen_transport
            seen_transport.add(kind)
        retry_pool = recovery_pool(kind, review_recovery=review_recovery,
                                   correction_response_recovery=correction_response_recovery)
        reserve = (retry_reserve() if retry_reserve else 0) if retry_pool == 'remaining' else 0
        if (kind in RETRYABLE_KINDS and origin == stage and attempt < limit and getattr(budget, retry_pool) > reserve and not repeated
                and not (stage == 'repair_turn' and issues == ['empty_turn_repair'])
                and not getattr(error, 'separate_transport_recovery', False)):
            backoff = getattr(error, 'retry_backoff', None)
            retry_delay = backoff.delay(attempt) if isinstance(backoff, RetryBackoff) else None
            if isinstance(backoff, RetryBackoff) and retry_delay is None:
                if trace:
                    trace('model_retry_deferred', {'stage': stage, 'kind': kind, 'attempt': attempt,
                        'retry_after_seconds': backoff.retry_after_seconds, 'max_wait_seconds': backoff.max_seconds})
            else:
                feedback = {'stage': stage, 'kind': kind, 'issues': issues}
                if length_recovered:
                    feedback['response_length_recovery'] = True
                if rejected is not None:
                    feedback['previous_response'] = rejected.model_dump(mode='json')
                if last_rejected is not None:
                    feedback['previous_response'] = deepcopy(last_rejected)
                    feedback['candidate_issues'] = list(last_candidate_issues)
                continue
        if preserve_rejected and kind == 'candidate_validation' and rejected is not None and origin == stage:
            if trace:
                trace('model_stage_exhausted', {'stage': stage, 'kind': kind, 'policy': 'existing_validation_guards', 'attempts': attempt})
            return rejected
        if trace:
            trace('model_stage_exhausted', {'stage': stage, 'kind': kind, 'policy': 'stop', 'attempts': attempt,
                'retry_budget_remaining': budget.remaining, 'retry_reserve': reserve,
                **({'review_retry_remaining': budget.review_remaining} if review_recovery else {}), **({'correction_response_retry_remaining': budget.correction_response_remaining} if correction_response_recovery else {}),
                'repeated_failure': repeated, 'prior_candidate_issues': last_candidate_issues or []})
        if not hasattr(error, 'failed_stage'):
            error.failed_stage = stage
        if last_candidate_issues and not getattr(error, 'prior_candidate_issues', None):
            error.prior_candidate_issues = tuple(last_candidate_issues)
        raise error
