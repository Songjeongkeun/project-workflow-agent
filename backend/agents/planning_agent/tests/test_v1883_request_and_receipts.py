"""Request contract and partial-preservation regressions; no live provider calls."""
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import coverage_issues, partial_preservation_inventory, review_segments
from core.planning_schema import TurnPlan, TurnOperation, TurnReview, CoverageTarget, SourceCoverage, CoverageFact
from core.request_planning import (
    RequestAction as A, RequestPlan as P, RequestReview as R,
    ACTION_CONTRACT, PLAN_PROMPT, REVIEW_PROMPT, structural_issues,
)
from planning_agent import ClaudeExtractor
from tests.test_v1881_completion_scope import replay_state
from tests.test_v1880_completion_coverage import turn_processor
from updates.answer_flow import process_turn

FIX = json.loads((Path(__file__).parent/'fixtures/v1883_contract_replay.json').read_text(encoding='utf-8'))


def state_for(requirements):
    with patch('tests.test_v1881_completion_scope.FIX', {'requirements': requirements}):
        return replay_state()


@pytest.mark.parametrize('scenario', ['retention', 'addition'])
def test_recorded_correct_mutation_plan_is_structurally_valid(scenario):
    plan = P.model_validate(FIX[scenario]['request_plan_candidate'])
    text = plan.actions[0].source_text
    assert not structural_issues(plan, text)
    assert plan.actions[0].action == 'requirements'
    assert plan.actions[0].query_kind == 'unknown'
    assert plan.actions[0].patch_areas == plan.actions[0].feature_ids == []
    assert not FIX[scenario]['request_semantic_review']['valid']  # Actual mistaken verdict.


def test_both_production_request_roles_receive_identical_action_contract():
    model = ClaudeExtractor.__new__(ClaudeExtractor)
    calls = []
    def request(payload, prompt, schema, **kwargs):
        calls.append((prompt, schema, kwargs.get('review', False)))
        return schema
    with patch.object(model, 'request', side_effect=request):
        model.plan_request({})
        model.review_request({})
    assert calls == [(PLAN_PROMPT, P, False), (REVIEW_PROMPT, R, True)]
    assert all(prompt.count(ACTION_CONTRACT) == 1 for prompt, _, _ in calls)
    schema = A.model_json_schema()['properties']
    assert schema['query_kind']['default'] == 'unknown'
    for field in ('action', 'source_text', 'query_kind', 'subject', 'patch_areas', 'feature_ids'):
        assert schema[field]['description']


@pytest.mark.parametrize('field,value', [('subject', 'FEAT-003'), ('query_kind', 'criteria'),
    ('patch_areas', ['behavior']), ('feature_ids', ['FEAT-003']), ('target_id', 'R0001')])
def test_shared_contract_does_not_relax_nonread_and_nonproposal_guards(field, value):
    text = '기존 조건을 변경해 줘.'
    action = A(action='requirements', source_text=text)
    setattr(action, field, value)
    assert structural_issues(P(actions=[action]), text)


def test_accurate_proposal_scope_still_works():
    text = '조회 기능의 선택적인 개선을 제안해 줘.'
    action = A(action='propose', source_text=text, optional_recommendation=True,
               recommendation_kinds=['S'], patch_areas=['behavior'], feature_ids=['FEAT-003'])
    assert not structural_issues(P(actions=[action]), text)


def deletion_case():
    # Reconstruct the already-added title search from the previous uploaded JSON
    # and the logged plan's exact previous fragments; original EV IDs are not reused.
    from tests.test_v1881_completion_scope import FIX as previous
    doc = deepcopy(previous['requirements'])
    feature = doc['release_scope']['features'][4]
    feature['behavior_and_value'] = feature['behavior_and_value'].replace('작업 장소로 검색할 수 있고', '작업 장소와 요청 제목으로 검색할 수 있고')
    feature['done_criteria'].append('요청 제목으로 검색할 수 있다.')
    doc['data_rules']['fields'][0]['purpose'] = '요청 내역 검색 조건으로 사용한다.'
    t, state = state_for(doc)
    plan = TurnPlan.model_validate(FIX['deletion']['plan'])
    for op in plan.operations:
        op.evidence_refs = []
    text = FIX['deletion']['request_plan_candidate']['actions'][0]['source_text']
    return t, state, plan, text


def recorded_receipt(payload):
    raw = FIX['deletion']['turn_semantic_review']
    return TurnReview(valid=True, issues=[], reviewed_targets=payload['required_review_targets'], coverage=raw['coverage'])


def leaf_receipt(payload):
    verdict = recorded_receipt(payload)
    row = next(r for r in payload['partial_preservation_inventory'] if r['item'] == 'R0019')
    assert row['whole_row_preserved'] is False
    targets = [r for r in row['unchanged_targets'] if r['path'] in (
        'data_rules.fields.required', 'data_rules.fields.source', 'data_rules.fields.related_features')]
    assert len(targets) == 3
    fact = verdict.coverage[2].facts[0]
    fact.targets = [target for target in fact.targets if target.path != 'data_rules.fields']
    fact.targets.extend(CoverageTarget.model_validate(target) for target in targets)
    return verdict


def test_recorded_row_receipt_is_rejected_but_exact_leaf_receipt_is_valid():
    t, before, plan, text = deletion_case()
    from core.planning_logic import apply_batch, Source
    # Apply via the ordinary turn path below; this direct validator case only
    # demonstrates the distinction using an isolated candidate.
    candidate = before.model_copy(deep=True)
    candidate.cells['data_rules.fields.purpose@R0019'].value = '요청 내역 목록에 표시한다.'
    payload = {'required_review_targets': [], 'partial_preservation_inventory': partial_preservation_inventory(t, before, candidate)}
    bad = recorded_receipt(payload)
    assert 'coverage_preservation_mismatch:data_rules.fields@R0019' in coverage_issues(bad, text, t, candidate, previous_state=before)
    good = leaf_receipt(payload)
    assert not coverage_issues(good, text, t, candidate, previous_state=before)
    assert before.cells['data_rules.fields.purpose@R0019'].value == '요청 내역 검색 조건으로 사용한다.'


def test_real_delete_recovers_receipt_without_replanning_or_repairing_valid_candidate():
    t, before, plan, text = deletion_case()
    calls = []
    def review(payload):
        calls.append(deepcopy(payload))
        return recorded_receipt(payload) if len(calls) == 1 else leaf_receipt(payload)
    model = Mock()
    model.review_turn = review
    processor = turn_processor(t, model, plan)
    processor.repair_turn = Mock(side_effect=AssertionError('must not change the valid plan'))
    processor._enable_turn_repair = True
    result = process_turn(processor, before, text, budget=RecoveryBudget(2))
    assert result.request_verified and not result.input_rejected, result.reviews
    assert processor.plan_turn.call_count == 1 and len(calls) == 2
    processor.repair_turn.assert_not_called()
    assert calls[0]['candidate_requirements'] == calls[1]['candidate_requirements']
    assert calls[0]['plan'] == calls[1]['plan']
    assert 'coverage_preservation_mismatch' in str(calls[1]['recovery_feedback'])
    expected = t.export(before)
    feature = expected['release_scope']['features'][4]
    feature['behavior_and_value'] = feature['behavior_and_value'].replace('작업 장소와 요청 제목으로 검색할 수 있고', '작업 장소로 검색할 수 있고')
    feature['done_criteria'].remove('요청 제목으로 검색할 수 있다.')
    expected['data_rules']['fields'][0]['purpose'] = '요청 내역 목록에 표시한다.'
    assert t.export(result.state) == expected
    assert result.state.cells['data_rules.fields.required@R0019'].value is True


def test_repeated_invalid_receipt_never_becomes_automatic_success():
    t, before, plan, text = deletion_case()
    model = Mock()
    model.review_turn = recorded_receipt
    result = process_turn(turn_processor(t, model, plan), before, text, budget=RecoveryBudget(2))
    assert result.input_rejected and not result.request_verified
    assert t.export(result.state) == t.export(before)


@pytest.mark.parametrize('field', ['purpose', 'required', 'source', 'related_features'])
def test_partial_inventory_lists_only_actual_unchanged_and_changed_addresses(field):
    t, before, _, _ = deletion_case()
    after = before.model_copy(deep=True)
    key = f'data_rules.fields.{field}@R0019'
    after.cells[key].value = {'purpose': '표시 용도', 'required': False, 'source': '담당자 입력', 'related_features': ['FEAT-001']}[field]
    row = next(r for r in partial_preservation_inventory(t, before, after) if r['item'] == 'R0019')
    assert row['changed_targets'] == [{'path': f'data_rules.fields.{field}', 'item': 'R0019'}]
    assert all(target['path'] != f'data_rules.fields.{field}' for target in row['unchanged_targets'])
    assert all(target['item'] == 'R0019' for target in row['unchanged_targets'])
    assert t.export(before) != t.export(after)


def test_partial_inventory_does_not_call_missing_and_false_the_same():
    t, before, _, _ = deletion_case()
    after = before.model_copy(deep=True)
    after.cells.pop('data_rules.fields.required@R0019')
    row = next(r for r in partial_preservation_inventory(t, before, after) if r['item'] == 'R0019')
    assert {'path': 'data_rules.fields.required', 'item': 'R0019'} in row['removed_targets']
    assert not any(x['path'].endswith('.required') for x in row['unchanged_targets'])


def test_unchanged_rows_need_no_additional_inventory():
    t, before, _, _ = deletion_case()
    assert not partial_preservation_inventory(t, before, before.model_copy(deep=True))


def test_production_turn_reviewer_receives_partial_preservation_catalog():
    model = ClaudeExtractor.__new__(ClaudeExtractor)
    payload = {'source_text': '기존 입력 조건은 유지해.', 'partial_preservation_inventory': [{'item': 'R0019', 'whole_row_preserved': False}]}
    model.request = Mock(return_value=TurnReview(valid=True, issues=[]))
    model.review_turn(payload)
    wire, prompt, schema = model.request.call_args.args
    assert wire['partial_preservation_inventory'] == payload['partial_preservation_inventory']
    assert 'unchanged_targets' in prompt and 'coverage_preservation_mismatch' in prompt
    assert schema is TurnReview and model.request.call_args.kwargs['review']


def _basic_six_steps_case(*, enable_optional_binding_audit=False):
    """Shared controlled wire fixture; no provider API access."""
    from planning_agent import build_processor
    from extraction.completion_coverage import CompletionInventory, SourceConditionSegment, SourceCondition, CompletionCoverageReview, CompletionReceipt, CriterionBinding
    from extraction.completion_evidence import CompletionBindingReview, BINDING_REVIEW_PROMPT
    t, before = state_for(FIX['basic_requirements'])
    rid = next(r for r, fid in before.public_ids.items() if fid == 'FEAT-003')
    base_behavior = before.cells[f'release_scope.features.behavior_and_value@{rid}'].value
    criteria_key = f'release_scope.features.done_criteria@{rid}'
    base_criteria = list(before.cells[criteria_key].value)
    added = '지급 대기와 지급 완료 상태로 목록을 필터링할 수 있다.'
    texts = {kind: FIX[kind]['request_plan_candidate']['actions'][0]['source_text'] for kind in ('retention', 'addition')}
    texts['deletion'] = '요청 내역 조회 기능에서 방금 추가한 상태 필터 조건만 삭제해 줘.'
    current = {'kind': 'read', 'binding_status': 'supported'}
    calls = []
    class OptionalAuditClaude(ClaudeExtractor):
        supports_completion_binding_audit = True
    model_class = OptionalAuditClaude if enable_optional_binding_audit else ClaudeExtractor
    model = model_class.__new__(model_class)
    def request(payload, prompt, schema, **kwargs):
        calls.append((current['kind'], schema.__name__, prompt))
        kind = current['kind']
        if schema is P:
            if kind in texts: return P(actions=[A(action='requirements', source_text=payload['source_text'])])
            if kind == 'read': return P(actions=[A(action='read', source_text=payload['source_text'], query_kind='criteria', subject='FEAT-002')])
            return P(actions=[A(action='read', source_text=payload['source_text'], query_kind=k, subject='FEAT-003' if k=='criteria' else None) for k in ('retention','criteria','technology')] + [A(action='document-status', source_text=payload['source_text'])])
        if schema is R:
            assert ACTION_CONTRACT in prompt
            return R(valid=True, issues=[], reviewed_action_indices=list(range(len(payload['plan']['actions']))))
        if schema is TurnPlan:
            if kind == 'retention': ops = [TurnOperation(action='replace', path='data_rules.storage_and_management', previous_text='90일', value='60일', quotes=[payload['source_text']])]
            elif kind == 'addition': ops = [TurnOperation(action='extend', path='release_scope.features.behavior_and_value', item=rid, value=added, quotes=[payload['source_text']]), TurnOperation(action='extend', path='release_scope.features.done_criteria', item=rid, value=[added], quotes=[payload['source_text']])]
            else: ops = [TurnOperation(action='replace', path='release_scope.features.behavior_and_value', item=rid, value=base_behavior, quotes=[payload['source_text']]), TurnOperation(action='replace', path='release_scope.features.done_criteria', item=rid, value=base_criteria, quotes=[payload['source_text']])]
            return TurnPlan(intent='requirements', operations=ops)
        if schema is TurnReview:
            targets = [CoverageTarget(path='data_rules.storage_and_management')] if kind=='retention' else [
                CoverageTarget(path='release_scope.features.behavior_and_value', item=rid),
                CoverageTarget(path='release_scope.features.done_criteria', item=rid)]
            return TurnReview(valid=True, issues=[], reviewed_targets=payload['required_review_targets'],
                coverage=[SourceCoverage(source_ref=i, facts=[CoverageFact(description=s, disposition='represented', targets=targets)])
                          for i,s in enumerate(review_segments(payload['source_text']))])
        if schema is CompletionInventory:
            return CompletionInventory(segments=[SourceConditionSegment(source_ref=i, facts=[SourceCondition(claim=added, disposition='required' if kind=='addition' else 'withdrawn', feature_ids=['FEAT-003'], quotes=[s['text']], reason='현재 추가 또는 삭제 지시')]) for i,s in enumerate(payload['source_segments'])])
        if schema is CompletionCoverageReview:
            features = payload['candidate_requirements']['release_scope']['features']
            criteria = next(f['done_criteria'] for f in features if f['id']=='FEAT-003')
            return CompletionCoverageReview(checks=[CompletionReceipt(fact_id=f['fact_id'], decision='covered' if kind=='addition' else 'not_required', bindings=[CriterionBinding(feature_id='FEAT-003', criterion_index=criteria.index(added), criterion_quote=added)] if kind=='addition' else [], missing_feature_ids=[], source_quotes=f['quotes'], reason='현재 후보의 추가 조건 또는 명시 삭제 확인') for f in payload['source_conditions']])
        if schema is CompletionBindingReview:
            # Explicitly exercise the new semantic stage, not a bypass. The
            # independent response refers only to the actual added criterion.
            assert kind == 'addition'
            assert prompt == BINDING_REVIEW_PROMPT and kwargs.get('review') is True
            assert payload['source_text'] == texts['addition']
            assert payload['bindings']
            facts = {f['fact_id']: f for f in payload['source_facts']}
            catalog = {f['feature_id']: {c['index']: c['text'] for c in f['criteria']}
                       for f in payload['feature_catalog']}
            ids = []
            for binding in payload['bindings']:
                assert binding['feature_id'] == 'FEAT-003'
                assert binding['fact_id'] in facts
                assert [catalog['FEAT-003'][i] for i in binding['criterion_indices']] == [added]
                ids.append(binding['binding_id'])
            status = current['binding_status']
            return CompletionBindingReview(supported_ids=ids if status == 'supported' else [],
                problems=[] if status == 'supported' else [
                    {'binding_id': i, 'status': status, 'reason': '모의 독립 검토에서 근거를 확정하지 못함'}
                    for i in ids])
        raise AssertionError(schema)
    model.request = request
    processor = build_processor(t, Mock(), plan_turn=model.plan_turn, review_turn=model.review_turn, plan_request=model.plan_request, review_request=model.review_request, require_semantic_audits=False, require_quality_audits=False)
    processor.model = model
    processor.assess = None
    return t, before, criteria_key, base_criteria, added, texts, current, calls, processor


def test_basic_six_steps_run_through_real_graph_with_standard_request_contract(tmp_path):
    """Actual graph/persistence/rendering; controlled LLM replies at the wire."""
    from main import Project
    from document.document_flow import document_status
    from core.rule_catalog import expand_requirements
    t, before, criteria_key, base_criteria, added, texts, current, calls, processor = _basic_six_steps_case()
    p = Project(tmp_path, 'BASIC', t, processor, diagnostics=True)
    p._commit(before)
    def run(kind, text):
        current['kind'] = kind
        result = p.chat(text)
        assert all(a['status']=='success' for a in result['actions']), result['message']
        return result
    original = p.output_path.read_bytes()
    run('read', '지급 완료 처리 기능의 완료 기준을 보여줘.')
    assert p.output_path.read_bytes() == original
    run('retention', texts['retention'])
    assert '60일' in t.export(p.read())['data_rules']['storage_and_management']
    run('addition', texts['addition'])
    assert added in p.read().cells[criteria_key].value
    run('deletion', texts['deletion'])
    assert p.read().cells[criteria_key].value == base_criteria
    natural_calls = len(calls)
    run('cli', '/state')
    assert len(calls) == natural_calls
    result = run('compound', '보관 정책과 요청 내역 조회 기능의 완료 기준과 기술 스택을 보여주고 기획서 상태도 알려줘.')
    assert '60일' in result['message'] and 'React' in result['message']
    expected = deepcopy(FIX['basic_requirements'])
    expected['data_rules']['storage_and_management'] = expected['data_rules']['storage_and_management'].replace('90일','60일')
    assert t.export(p.read()) == expected
    restarted = Project(tmp_path, 'BASIC', t, processor, diagnostics=True)
    assert t.export(restarted.read()) == expected
    assert not p.read().input_requests and not p.read().questions
    assert document_status(p.output_path)['status'] == 'pending'
    assert expand_requirements(json.loads(p.rules_path.read_text(encoding='utf-8'))) == expected

    assert not any(name == 'CompletionBindingReview' for _, name, _ in calls)
