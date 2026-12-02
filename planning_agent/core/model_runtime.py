# 모델 응답을 검증하고 작업 전체가 공유하는 복구 예산 안에서 실패 단계를 재시도한다.


from copy import deepcopy
from dataclasses import dataclass, field
from contextvars import ContextVar
from time import sleep
import re
import unicodedata
from pydantic import ValidationError

MAX_EXTRA_ATTEMPTS = 5
MAX_STAGE_ATTEMPTS = 2
RETRYABLE_KINDS = frozenset({'connection', 'server_transient', 'response_schema', 'candidate_validation', 'rate_limited_transient', 'response_length', 'provider_schema_complexity'})


# 모델 오류의 종류와 세부 검증 이슈를 보존하는 예외 자료형이다.
class ModelError(RuntimeError):
    # 모델 실패의 종류와 복구 가능한 검증 오류를 기록한다.
    def __init__(self, message: str, *, kind: str = 'unknown', issues=()):
        super().__init__(message)
        self.kind = kind
        self.issues = tuple(issues)


# 한 요청의 모든 모델 단계가 공유하는 남은 복구 횟수와 전송 대안을 관리한다.
@dataclass
class RecoveryBudget:
    remaining: int = MAX_EXTRA_ATTEMPTS
    
    provider_fallbacks: set[tuple[str, str]] = field(default_factory=set, repr=False)


_active_budget = ContextVar("planning_model_budget", default=None)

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
def run_model_stage(model, payload, schema, stage, *, trace=None, budget=None, check=None, preserve_rejected=False, retry_reserve=None):
    from core.planning_schema import RecoveryIssue
    from core.response_normalization import normalize_model_response
    budget = budget if budget is not None else RecoveryBudget()
    feedback = None
    seen_failures = set()
    seen_transport = set()
    length_recovered = False
    last_rejected = None
    last_candidate_issues = None
    
    limit = 1 + MAX_EXTRA_ATTEMPTS
    for attempt in range(1, limit + 1):
        arguments = deepcopy(payload)
        if feedback is not None:
            budget.remaining -= 1
            if kind == 'rate_limited_transient':
                delay = max(1.0, min(10.0, getattr(error, 'retry_after', 1.0)))
                if trace:
                    trace('model_rate_limit_backoff', {'stage': stage, 'seconds': delay})
                sleep(delay)
            arguments['recovery_feedback'] = deepcopy(feedback)
        if trace:
            trace('model_stage_attempt', {'stage': stage, 'attempt': attempt, 'retry_budget_remaining': budget.remaining})
        candidate = None
        rejected = None
        try:
            token = _active_budget.set(budget)
            try:
                response = validated_model_response(model(arguments), schema)
            finally:
                _active_budget.reset(token)
            candidate = validated_model_response(normalize_model_response(response), schema)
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
        reserve = retry_reserve() if retry_reserve else 0
        if kind in RETRYABLE_KINDS and origin == stage and attempt < limit and budget.remaining > reserve and not repeated:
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
                'repeated_failure': repeated, 'prior_candidate_issues': last_candidate_issues or []})
        if not hasattr(error, 'failed_stage'):
            error.failed_stage = stage
        if last_candidate_issues and not getattr(error, 'prior_candidate_issues', None):
            error.prior_candidate_issues = tuple(last_candidate_issues)
        raise error
