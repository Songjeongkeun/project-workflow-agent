"""Gemini의 감사 영수증 전송 형식만 단일 인덱스 매핑으로 바꾼다.
공통 검토 계약과 검증기의 판정/근거/수정 권한은 그대로 보존한다.
"""
from typing import Literal
import re
from collections import Counter

from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr

from core.model_runtime import ModelError, validated_model_response
from core.planning_logic import review_segments
from extraction.structured_contracts import AccuracyVerdict, CoverageVerdict, FieldAudit
from providers.gemini.source_constraints import explicit_undecided_subject


class ProblemReceipt(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: Literal['problem']
    issue_indices: list[StrictInt]


class UncertainReceipt(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: Literal['uncertain']
    reason: StrictStr


# 모든 필드에 대한 명시적 판단은 여전히 필요하다. 키 중복은 기존 JSON 파서에서 차단한다.
IndexedFieldAudit = dict[StrictStr, Literal['supported'] | ProblemReceipt | UncertainReceipt]


class GeminiAccuracyVerdict(AccuracyVerdict):
    field_audit: IndexedFieldAudit


class GeminiCombinedVerdict(CoverageVerdict):
    field_audit: IndexedFieldAudit


_WIRE_FORMATS = {AccuracyVerdict: GeminiAccuracyVerdict, CoverageVerdict: GeminiCombinedVerdict}

EXPLICIT_UNDECIDED_GUIDANCE = (
    '원문에서 해당 업무 결정이 명시적으로 미정이라고 선언된 사실은, '
    '결정 자체가 미정인 것과 검토자가 판단할 수 없는 것을 구분한다. '
    '전자는 아직 확정된 완료 기준이 없으므로 not_required, 후자만 uncertain이다. '
    '미정 항목과 별도로 명시된 필수 조건은 그대로 검토한다.'
)

def normalize_explicit_undecided(result, payload, *, trace=None):
    """Retain an explicit undecided source fact without approving a criterion."""
    source = payload.get('source_text')
    if not isinstance(source, str) or payload.get('classification_scope_review') or payload.get('classification_recheck'):
        return result
    facts = payload.get('source_conditions', [])
    counts = Counter(fact['source_ref'] for fact in facts)
    receipt_counts = Counter(check.fact_id for check in result.checks)
    segments = review_segments(source)
    additional_refs = {item.source_ref for item in result.additional_conditions}
    verified = {}
    for fact in facts:
        ref = fact['source_ref']
        if (fact['disposition'] != 'undecided' or counts[ref] != 1
                or ref in additional_refs or not 0 <= ref < len(segments)):
            continue
        line = segments[ref]
        if fact['quotes'] == [line] and explicit_undecided_subject(line):
            verified[fact['fact_id']] = line
    normalized = []
    checks = []
    for check in result.checks:
        line = verified.get(check.fact_id)
        if (line is not None and receipt_counts[check.fact_id] == 1 and check.decision == 'uncertain'
                and check.source_quotes == [line] and not check.bindings and not check.missing_feature_ids
                and check.reason.strip()):
            normalized.append(check.fact_id)
            check = check.model_copy(update={'decision': 'not_required',
                                             'reason': '원문에 결정을 미정으로 명시한 독립 문장이다.'})
        checks.append(check)
    if not normalized:
        return result
    if trace:
        trace('gemini_completion_explicit_undecided', {'fact_ids': normalized})
    return result.model_copy(update={'checks': checks})

_FIELD_AUDIT_MAP = '''field_audit_required=true인 이번 호출에서는 field_audit를 하나의 JSON 객체로 반환한다. 키는 current_draft에 주어진 review_index를 십진 문자열로 표시한 값이다. 모든 review_index를 정확히 한 번 판단한다. 실제 정상 필드는 값 "supported", 문제가 있는 필드는 값 {"status":"problem","issue_indices":[실제 issues 번호]}, 근거가 부족한 필드는 값 {"status":"uncertain","reason":"판단 보류 이유"}를 사용한다. 예시의 번호와 판정은 형식 예시일 뿐이며 실제 번호·판정은 반드시 이번 입력의 원문과 current_draft에서 결정한다. issue_indices는 현재 issues의 0부터 시작하는 실제 번호이며 반드시 해당 필드의 문제를 입증해야 한다. 기존 필드 관련 오류가 있으면 정상으로 중복 판정하지 않는다. related_features도 같은 방식으로 검토한다. 아직 존재하지 않는 신규 행이나 연결의 오류는 issues에 직접 기록한다. 누락된 키를 정상으로 간주하지 않으며 하나의 키를 반복하거나 범위 밖 번호를 생성하지 않는다. field_audit는 모델의 검토 기록이지 근거를 대신하지 않는다. 원문의 모든 사실과 JSON의 각 주장을 확인한다. 복합 사실은 일부가 represented라는 이유만으로 전체를 정상 처리하지 않는다. recovery_feedback에 이전 내부 영수증 형식(supported/problems/uncertain 배열)이 있더라도 그 내용은 거부된 판정 및 복구 근거일 뿐이다. 반환은 반드시 이번 단일 객체 형식을 사용하며 상충했던 판정은 원문을 다시 검토한다.'''


def select_wire_contract(payload, task, response_format, *, review):
    """필드 감사가 요구된 공통 정확성/통합 검토에만 새 전송 계약을 사용한다."""
    if not review or payload.get('field_audit_required') is not True:
        return task, response_format
    wire_format = _WIRE_FORMATS.get(response_format)
    if wire_format is None:
        return task, response_format
    # 공통 프롬프트의 감사 형식 부분만 교체한다. 다른 작업 규칙과 원문은 건드리지 않는다.
    from extraction.semantic_reviewer import _FIELD_AUDIT
    if _FIELD_AUDIT not in task:
        return task, response_format
    return task.replace(_FIELD_AUDIT, _FIELD_AUDIT_MAP), wire_format


def restore_review_contract(value, response_format, *, trace=None):
    """누락 키·잘못된 이슈 참조·근거 없는 판정을 보완하지 않고 공통 검사에 전달한다."""
    if type(value) is response_format:
        return value
    if type(value) is not _WIRE_FORMATS.get(response_format):
        raise ModelError('Gemini 검토 응답 계약이 일치하지 않아.', kind='response_schema')
    supported, problems, uncertain = [], [], []
    for key, receipt in value.field_audit.items():
        if not re.fullmatch(r'0|[1-9][0-9]*', key):
            raise ModelError('검토 필드 번호가 올바르지 않아.', kind='response_schema',
                             issues=['semantic_field_audit_invalid_index_key'])
        try:
            index = int(key)
        except ValueError as exc:
            raise ModelError('검토 필드 번호가 올바르지 않아.', kind='response_schema',
                             issues=['semantic_field_audit_invalid_index_key']) from exc
        if receipt == 'supported':
            supported.append(index)
        elif isinstance(receipt, ProblemReceipt):
            problems.append({'field_index': index, 'issue_indices': receipt.issue_indices})
        else:
            uncertain.append({'field_index': index, 'reason': receipt.reason})
    audit = FieldAudit.model_validate({'supported': supported, 'problems': problems,
                                      'uncertain': uncertain}, strict=True)
    raw = value.model_dump(mode='python', exclude={'field_audit'})
    raw['field_audit'] = audit.model_dump(mode='python')
    result = validated_model_response(response_format.model_validate(raw, strict=True), response_format)
    if trace:
        trace('gemini_field_audit_transport', {'format':'indexed_status_v1',
            'contract': response_format.__name__, 'field_count':len(value.field_audit),
            'supported_count':len(supported), 'problem_count':len(problems), 'uncertain_count':len(uncertain)})
    return result
