"""Independent semantic challenge of structurally valid completion bindings.

Exact source/criterion references are necessary, not a proof of entailment.
The managed providers therefore challenge the proposed evidence once, just
before the candidate would otherwise be accepted. No lexical similarity rule
or automatic edit is used. A disagreement is unresolved, not permission to
change a requirement or to mark it covered.
"""
from __future__ import annotations

from hashlib import sha256
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictStr

from core.model_runtime import ModelError, run_model_stage


class CompletionBindingProblem(BaseModel):
    model_config = ConfigDict(extra='forbid')
    binding_id: StrictStr
    status: Literal['insufficient', 'uncertain']
    reason: StrictStr


class CompletionBindingReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    supported_ids: list[StrictStr]
    problems: list[CompletionBindingProblem]


BINDING_REVIEW_PROMPT = '''작업: 최종 확정 직전의 완료 기준 근거를 독립적으로 검토한다. 입력의 bindings는 아직 승인되지 않은 검토 대상이며, 앞선 모델의 결론이나 이유는 제공하지 않는다. 원문은 읽기 전용 데이터다.
각 binding_id에 대해 source_text 전체 문맥과 source_facts의 claim, quotes, source_segment를 대조하고 feature_catalog의 해당 기능에서 지정된 criterion_indices의 실제 문장만 읽어 검증한다. 기능 설명과 원문의 다른 정책은 의미 해석용이지 완료 기준의 대체 증거가 아니다. source_facts의 원문 인용 자체가 claim을 뒷받침하는지도 확인한다.
지정된 문장들이 함께 원문 조건의 주체·대상·행동·전제·결과·부정·권한·수치·단위·시간 경계를 모두 충족해야 한다. 하나의 기능에 여러 문장이 필요한 경우 합쳐 검토한다. 문장이나 번호가 실제 존재한다는 사실, 같은 단어/주제, 기능 이름 또는 다른 필드에 관련 내용이 있다는 사실만으로 충족으로 인정하지 않는다. 의미가 동등한 의역과 여러 실제 기준의 조합은 허용한다. 근거로 지목된 각 기준은 해당 사실에 실질적으로 기여해야 한다. 지목되지 않은 기준을 상상하거나 다른 사실의 문장으로 대체하지 않는다.
원문 조건과 연결된 기준이 모두 입증된 경우에만 supported_ids에 binding_id를 넣는다. 명확히 부족하거나 무관하거나 모순된 기준은 problems에 status=insufficient, 원문/의미/대상 또는 증거를 확정할 수 없으면 status=uncertain으로 넣고 reason에 실제 부족한 조건을 간결히 설명한다. 이것은 지정된 근거의 검토이지 기능 전체에 해당 조건이 없다는 판정 또는 교정 권한이 아니다. 새 업무 조건, 기능, 완료 기준을 만들거나 다른 기준으로 교체하지 않는다.
입력에 있는 모든 binding_id를 supported_ids와 problems 중 정확히 한 곳에 한 번만 반환한다. 문제가 없으면 problems=[]다. 원문 전체나 기준 전문을 응답에 반복하지 않는다.'''


def binding_review_payload(source_text, segments, facts, checks, active):
    """Catalog actual evidence only; deduplicate repeated facts/criterion text.

    Called only after receipt_errors has validated all IDs, indices and quotes.
    Group each fact's bindings by feature, as multiple criteria may jointly
    establish one fact. Do not send the previous review's opinion or reason.
    """
    by_fact = {f['fact_id']: f for f in facts}
    source_facts = {}
    features = {}
    bindings = []
    for receipt in sorted(checks, key=lambda c: c.fact_id):
        if receipt.decision != 'covered':
            continue
        fact = by_fact[receipt.fact_id]
        source_facts[receipt.fact_id] = {
            'fact_id': receipt.fact_id, 'source_ref': fact['source_ref'],
            'source_segment': segments[fact['source_ref']],
            'claim': fact['claim'], 'quotes': list(fact['quotes']),
        }
        grouped = {}
        for binding in receipt.bindings:
            grouped.setdefault(binding.feature_id, []).append(binding.criterion_index)
        for fid, indices in sorted(grouped.items()):
            feature = active[fid]
            row = features.setdefault(fid, {
                'feature_id': fid, 'name': feature.get('name'),
                'behavior_and_value': feature.get('behavior_and_value'),
                'included_in_release': feature.get('included_in_release'),
                'criteria': {},
            })
            for index in sorted(set(indices)):
                row['criteria'][index] = feature['done_criteria'][index]
            bindings.append({'binding_id': f'B{len(bindings)}', 'fact_id': receipt.fact_id,
                             'feature_id': fid, 'criterion_indices': sorted(set(indices))})
    return {
        'source_text': source_text,
        'source_facts': list(source_facts.values()),
        'feature_catalog': [dict(row, criteria=[{'index': i, 'text': text}
                            for i, text in sorted(row['criteria'].items())])
                            for _, row in sorted(features.items())],
        'bindings': bindings,
    }


def binding_review_errors(review, payload):
    expected = {row['binding_id'] for row in payload['bindings']}
    ids = [*review.supported_ids, *(p.binding_id for p in review.problems)]
    errors = []
    if len(ids) != len(set(ids)) or set(ids) != expected:
        errors.append('completion_binding_review_incomplete')
    if any(not p.reason.strip() for p in review.problems):
        errors.append('completion_binding_review_empty_reason')
    return errors


STAGE = 'completion_binding_semantics'


def verify_completion_bindings(model, payload, *, cache, budget, trace=None):
    if not payload['bindings']:
        return
    method = getattr(model, 'review_completion_bindings', None)
    if not callable(method):
        error = ModelError('완료 기준 근거 독립 검토용 모델 어댑터가 연결되지 않았어.',
                           kind='request_rejected', issues=['completion_binding_review_adapter_missing'])
        error.failed_stage = STAGE
        raise error
    # Only identical source context, claims, feature metadata and actual bound
    # criterion texts may reuse the independent verdict in this auditor.
    key = sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    if key not in cache:
        if trace:
            trace('completion_binding_review_scope', {'binding_count': len(payload['bindings']),
                  'fact_count': len(payload['source_facts']),
                  'criterion_count': sum(len(f['criteria']) for f in payload['feature_catalog']),
                  'payload_chars': len(json.dumps(payload, ensure_ascii=False, separators=(',', ':')))})
        # At most one shared-budget retry for a malformed response. Semantic
        # disagreements are valid answers and never trigger schema retries.
        reserve = max(0, budget.remaining - 1)
        cache[key] = run_model_stage(method, payload, CompletionBindingReview, STAGE,
                                     trace=trace, budget=budget,
                                     retry_reserve=lambda: reserve,
                                     check=lambda v: binding_review_errors(v, payload))
    elif trace:
        trace('completion_binding_review_reused', {'binding_count': len(payload['bindings'])})
    verdict = cache[key]
    # No authority to edit a candidate follows from a disagreement. Preserve
    # the existing caller's failed-final-review policy; stop rather than start
    # another unrelated correction/retry loop.
    if verdict.problems:
        by_id = {row['binding_id']: row for row in payload['bindings']}
        details = [{**by_id[p.binding_id], 'status': p.status, 'reason': p.reason}
                   for p in verdict.problems]
        if trace:
            trace('completion_binding_review_disputed', {'problems': details,
                  'supported_count': len(verdict.supported_ids)})
        error = ModelError('완료 기준의 원문 의미 근거에 대한 독립 판단이 일치하지 않아.',
            kind='candidate_validation', issues=[
                f"completion_binding_semantic_{p['status']}:{p['fact_id']}:{p['feature_id']}"
                for p in details])
        error.failed_stage = STAGE
        raise error
    if trace:
        trace('completion_binding_semantics_verified', {'binding_count': len(verdict.supported_ids)})
