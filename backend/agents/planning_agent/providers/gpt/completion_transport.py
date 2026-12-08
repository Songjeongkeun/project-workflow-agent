"""Reference-only GPT completion transport; the common business receipts stay intact.

A verified inventory already fixes fact identity and its exact source anchors.
The model reviews classification and coverage, not mechanical copies of those
anchors. New facts still need model-supplied, independently checked evidence.
"""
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


class CriterionReference(BaseModel):
    model_config = ConfigDict(extra='forbid')
    feature_id: StrictStr
    criterion_index: StrictInt


class CompletionFactDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    fact_id: StrictStr
    decision: Literal['covered', 'missing', 'not_required', 'uncertain']
    bindings: list[CriterionReference]
    missing_feature_ids: list[StrictStr]
    reason: StrictStr


class SupplementalDecision(CompletionFactDecision):
    source_quotes: list[StrictStr]


class SupplementalReference(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source_ref: StrictInt
    condition: SourceCondition
    check: SupplementalDecision


class CompletionReferenceReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    checks: list[CompletionFactDecision]
    additional_conditions: list[SupplementalReference]


class ClassificationDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    fact_id: StrictStr
    disposition: Literal['required', 'other']
    feature_ids: list[StrictStr]
    reason: StrictStr


class CompletionClassificationReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    decisions: list[ClassificationDecision]


def _source_anchor(payload, records):
    """Only exact, supplied, source-local quotes may be copied by Python."""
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


def review_known_facts(request, payload, prompt, *, trace=None):
    """Replace repeated source-quote output with an exact known fact reference."""
    facts = payload['source_conditions']
    anchors = _source_anchor(payload, ((f['fact_id'], f['source_ref'], f['quotes']) for f in facts))
    # Retain the shared business prompt and all existing scoped/retry rules. Only
    # the wire evidence instruction and the scoped supplemental rule differ.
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
    # Feedback is in the common receipt format. Do not ask GPT to copy the
    # already-owned source anchors again from the previous response either.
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
    def attach_evidence(check, source_quotes):
        bindings = []
        for ref in check.bindings:
            criteria = (rows.get(ref.feature_id, {}).get('done_criteria') or []
                        if ref.feature_id in active_ids else [])
            index = ref.criterion_index
            # Keep invalid references visible to the common per-fact validator,
            # which can retain valid receipts and retry only unresolved facts.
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


def reclassify_known_facts(request, payload, *, trace=None):
    """The existing scoped classification only changes actual decision fields."""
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
    # No alternate business prompt: reuse the common classification policy, with
    # only the mutable decision fields in the response instead of full rows.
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
    # The common _scoped_inventory_errors still validates all source identities,
    # active feature mappings, dispositions, and the reconstructed full inventory.
    if trace:
        trace('completion_classification_reference_transport', {'disputed_fact_count': len(received)})
    return CompletionInventory(segments=rows)
