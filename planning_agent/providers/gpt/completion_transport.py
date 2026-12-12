# 공통 완료 기준 계약을 유지하고, 검증된 원문 인용의 반복 전송만 GPT 참조로 줄인다.
from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr

from core.model_runtime import ModelError, validated_model_response
from core.planning_logic import review_segments
from extraction.completion_coverage import (
    CompletionCoverageReview, CompletionInventory, CompletionReceipt,
    CriterionBinding, SourceCondition, SourceConditionSegment, SupplementalCondition, features,
    COVERAGE_PROMPT, REFERENCE_COVERAGE_PROMPT,
    REFERENCE_SCOPED_COVERAGE_PROMPT, REFERENCE_CLASSIFICATION_PROMPT,
)


# 완료 기준 근거의 참조 정보를 담는다.
class CriterionReference(BaseModel):
    model_config = ConfigDict(extra='forbid')
    feature_id: StrictStr
    criterion_index: StrictInt


# 완료 기준 사실의 반영 판정을 담는다.
class CompletionFactDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    fact_id: StrictStr
    decision: Literal['covered', 'missing', 'not_required', 'uncertain']
    bindings: list[CriterionReference]
    missing_feature_ids: list[StrictStr]
    reason: StrictStr


# 추가 근거에 대한 모델 판정을 담는다.
class SupplementalDecision(CompletionFactDecision):
    source_quotes: list[StrictStr]


# 추가 원문 근거의 참조 정보를 담는다.
class SupplementalReference(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source_ref: StrictInt
    condition: SourceCondition
    check: SupplementalDecision


# 완료 기준 검토의 원문 참조 응답을 정의한다.
class CompletionReferenceReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    checks: list[CompletionFactDecision]
    additional_conditions: list[SupplementalReference]


# 완료 기준의 분류 판정을 담는다.
class ClassificationDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    fact_id: StrictStr
    disposition: Literal['required', 'other']
    feature_ids: list[StrictStr]
    reason: StrictStr


# 완료 기준 분류 검토의 응답을 정의한다.
class CompletionClassificationReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    decisions: list[ClassificationDecision]


# 현재 원문 구간에 주어진 정확한 인용만 복사한다.
def _source_anchor(payload, records):
    segments = review_segments(payload['source_text'])
    refs = {s['index']: s['text'] for s in payload['source_segments']}
    result = {}
    for fid, ref, quotes in records:
        if (fid in result or type(ref) is not int or not 0 <= ref < len(segments)
                or refs.get(ref) != segments[ref] or not quotes
                or any(not isinstance(q, str) or not q.strip() or q not in segments[ref]
                       for q in quotes)):
            raise ModelError('기존 원문 근거를 참조할 수 없어.', kind='request_payload')
        result[fid] = list(quotes)
    return result


# 이미 검증된 원문 인용에 대해 반복 출력을 대신할 정확한 사실 참조를 구성한다.
def review_known_facts(request, payload, prompt, *, trace=None):
    facts = payload['source_conditions']
    anchors = _source_anchor(payload, ((f['fact_id'], f['source_ref'], f['quotes']) for f in facts))
    # 공통 업무 지침과 기존 범위·재시도 규칙을 유지하면서 전송용 근거 지침만 조정한다.
    if not prompt.startswith(COVERAGE_PROMPT):
        raise ModelError('완료 기준 요청 계약이 일치하지 않아.', kind='request_payload')
    base = (REFERENCE_SCOPED_COVERAGE_PROMPT if payload.get('classification_scope_review')
            else REFERENCE_COVERAGE_PROMPT)
    task = base + prompt[len(COVERAGE_PROMPT):]
    candidate = payload['candidate_requirements']
    rows = features(candidate)
    active_ids = {f['id'] for f in payload['active_features']}
    wire_rows = [{**row, 'done_criteria': [
        {'criterion_index': index, 'text': criterion}
        for index, criterion in enumerate(row.get('done_criteria') or [])]}
        for row in candidate['release_scope']['features']]
    wire = {**payload, 'candidate_requirements': {
        **candidate, 'release_scope': {**candidate['release_scope'], 'features': wire_rows}}}
    # 이미 확인한 인용은 이전 응답을 피드백으로 보낼 때도 다시 출력할 필요가 없다.
    feedback = payload.get('recovery_feedback') or {}
    previous = feedback.get('previous_response')
    if isinstance(previous, dict) and isinstance(previous.get('checks'), list):
        compact = {**previous, 'checks': [
            {**{k: v for k, v in check.items() if k not in ('source_quotes', 'bindings')},
             'bindings': [{k: v for k, v in b.items() if k != 'criterion_quote'} for b in check.get('bindings', [])]}
            if isinstance(check, dict) else check for check in previous['checks']]}
        wire = {**wire, 'recovery_feedback': {**feedback, 'previous_response': compact}}
    response = validated_model_response(
        request(wire, task, CompletionReferenceReview, review=True), CompletionReferenceReview)
    if any(c.fact_id not in anchors for c in response.checks):
        raise ModelError('원문 사실 번호가 검토 범위에 없어.', kind='candidate_validation',
                         issues=['completion_coverage_receipts_incomplete'])
    # 모델이 선택한 참조 번호를 실제 원문 근거에 연결한다.
    def attach_evidence(check, source_quotes):
        bindings = []
        for ref in check.bindings:
            criteria = (rows.get(ref.feature_id, {}).get('done_criteria') or []
                        if ref.feature_id in active_ids else [])
            index = ref.criterion_index
            # 공통 사실 검증기가 잘못된 참조를 찾고 미해결 사실만 재검토할 수 있게 원래 값을 유지한다.
            quote = criteria[index] if 0 <= index < len(criteria) else ''
            bindings.append(CriterionBinding(**ref.model_dump(), criterion_quote=quote))
        return CompletionReceipt(**check.model_dump(exclude={'bindings', 'source_quotes'}),
                                 source_quotes=source_quotes, bindings=bindings)

    checks = [attach_evidence(c, anchors[c.fact_id]) for c in response.checks]
    additional = [SupplementalCondition(source_ref=row.source_ref, condition=row.condition,
                   check=attach_evidence(row.check, row.check.source_quotes))
                  for row in response.additional_conditions]
    if trace:
        trace('completion_reference_transport', {'known_fact_count': len(facts),
               'returned_fact_count': len(checks), 'new_condition_count': len(response.additional_conditions)})
    return CompletionCoverageReview(checks=checks, additional_conditions=additional)


# 기존 원문 재분류 범위에서 실제 분류 결정 필드만 변경할 수 있도록 구성한다.
def reclassify_known_facts(request, payload, *, trace=None):
    rows = [SourceConditionSegment.model_validate(row, strict=True)
            for row in payload['classification_scope']]
    by_id = {f'S{row.source_ref}-F{n}': fact for row in rows for n, fact in enumerate(row.facts)}
    _source_anchor(payload, ((f'S{row.source_ref}-F{n}', row.source_ref, fact.quotes)
                             for row in rows for n, fact in enumerate(row.facts)))
    expected = payload['disputed_fact_ids']
    mapping = set(payload.get('mapping_disputed_fact_ids', []))
    if (not expected or len(expected) != len(set(expected)) or not set(expected) <= by_id.keys()
            or not mapping <= set(expected) or any(by_id[fid].disposition not in ('required', 'other')
                                                  for fid in expected)):
        raise ModelError('재분류 대상이 올바르지 않아.', kind='request_payload')
    # 공통 원문 분류 기준을 재사용하고 응답에는 바뀔 수 있는 결정 필드만 둔다.
    response = validated_model_response(request(payload, REFERENCE_CLASSIFICATION_PROMPT,
                 CompletionClassificationReview, review=True), CompletionClassificationReview)
    received = [c.fact_id for c in response.decisions]
    if len(received) != len(set(received)) or set(received) != set(expected):
        raise ModelError('재분류 대상 번호가 일치하지 않아.', kind='candidate_validation',
                         issues=['completion_classification_scope_mismatch'])
    for decision in response.decisions:
        prior = by_id[decision.fact_id]
        if decision.fact_id not in mapping and prior.feature_ids != decision.feature_ids:
            raise ModelError('허용되지 않은 기능 연결 변경이 있어.', kind='candidate_validation',
                             issues=['completion_classification_fact_identity_changed'])
        prior.disposition = decision.disposition
        prior.feature_ids = list(decision.feature_ids)
        prior.reason = decision.reason
    # 재구성한 전체 원문 목록과 식별자, 활성 기능 연결, 분류 판정은 공통 검증기가 검사한다.
    if trace:
        trace('completion_classification_reference_transport', {'disputed_fact_count': len(received)})
    return CompletionInventory(segments=rows)
