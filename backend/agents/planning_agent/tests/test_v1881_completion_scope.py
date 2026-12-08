"""Regression replay and scope boundaries; provider responses are recorded/mocked."""
from copy import deepcopy
import json
from pathlib import Path
from types import MethodType
from unittest.mock import Mock, patch

import pytest

from core.model_runtime import RecoveryBudget
from core.planning_logic import TurnResult, review_segments
from core.planning_schema import (
    Cell, CoverageFact, CoverageTarget, SourceCoverage, ProjectState, Row,
    IDENTITIES, SYSTEM_OWNED_PATHS, REVIEW_VERSION, Template, TurnPlan,
    TurnOperation, TurnReview, validate_state,
)
from extraction.completion_coverage import (
    CompletionAuditor, CompletionInventory, SourceConditionSegment,
    SourceCondition, CompletionCoverageReview, turn_completion_scope,
)
from proposals.proposal_flow import digest
from tests.test_v1862_regression import cell
from tests.test_v1880_completion_coverage import (
    Adapter, TEXT, PARTIAL, COMPLETE, DISPLAY, F, initial_candidate,
    inventory, receipt, turn_processor,
)
from updates.answer_flow import process_turn

FIX = json.loads((Path(__file__).parent / 'fixtures/v1881_retention_replay.json').read_text(encoding='utf-8'))
MUTATION = FIX['request']['actions'][0]['source_text']


def replay_state():
    t = Template(Path(__file__).resolve().parents[1] / 'templates/planning-template.json')
    s = ProjectState()
    for section, fields in FIX['requirements'].items():
        for name, value in fields.items():
            path = section + '.' + name
            if path in t.rows:
                for row in value:
                    rid = f'R{s.next_row:04d}'
                    s.next_row += 1
                    s.rows[rid] = Row(path=path, label=row[IDENTITIES[path].rsplit('.', 1)[-1]])
                    if path == 'release_scope.features':
                        s.public_ids[rid] = row['id']
                    for field, val in row.items():
                        leaf = path + '.' + field
                        if leaf not in SYSTEM_OWNED_PATHS and val not in (None, [], ''):
                            s.cells[leaf + '@' + rid] = cell(val)
            elif value not in (None, [], ''):
                s.cells[path] = cell(value)
    s.next_feature_id = 6
    s.source_review_status = 'verified'
    s.source_review_version = REVIEW_VERSION
    s.source_review_digest = digest(t.export(s))
    validate_state(t, s)
    assert t.export(s) == FIX['requirements']
    return t, s


def replay_adapter():
    bad = FIX['erroneous_audit']
    segments = sorted({f['source_ref'] for f in bad['facts']})
    inv = CompletionInventory(segments=[SourceConditionSegment(source_ref=i, facts=[
        SourceCondition.model_validate({k: v for k, v in fact.items() if k not in ('fact_id', 'source_ref')})
        for fact in bad['facts'] if fact['source_ref'] == i]) for i in segments])
    model = Adapter(inv, respond=lambda _: CompletionCoverageReview.model_validate(bad['review']))
    def review(p):
        return TurnReview(valid=True, issues=[], reviewed_targets=p['required_review_targets'],
                          coverage=FIX['first_review']['coverage'])
    model.review_turn = Mock(side_effect=review)
    return model


def retention_plan():
    return TurnPlan(intent='requirements', operations=[TurnOperation(
        action='replace', path='data_rules.storage_and_management',
        previous_text='90일', value='60일', quotes=[review_segments(MUTATION)[0]])])


def test_recorded_global_audit_was_the_regression_not_request_parser():
    t, s = replay_state()
    candidate = t.export(s)
    candidate['data_rules']['storage_and_management'] = candidate['data_rules']['storage_and_management'].replace('90일', '60일')
    model = replay_adapter()
    problems = CompletionAuditor(model).audit(MUTATION, candidate, before=t.export(s))
    assert len(problems) == 3
    assert {fid for p in problems for fid in p['feature_ids']} == {'FEAT-001', 'FEAT-002', 'FEAT-003', 'FEAT-004'}
    assert len(FIX['request']['actions']) == 5 and FIX['first_review']['valid']


def test_recorded_retention_update_never_enters_unrelated_completion_repair():
    t, before = replay_state()
    model = replay_adapter()
    p = turn_processor(t, model, retention_plan())
    p._enable_turn_repair = True
    p.repair_turn = Mock(side_effect=AssertionError('no completion repair for policy update'))
    budget = RecoveryBudget(0)
    result = process_turn(p, before, MUTATION, budget=budget)
    assert result.request_verified and not result.input_rejected, result.reviews
    expected = deepcopy(FIX['requirements'])
    expected['data_rules']['storage_and_management'] = expected['data_rules']['storage_and_management'].replace('90일', '60일')
    assert t.export(result.state) == expected
    assert t.export(before) == FIX['requirements']
    assert model.review_turn.call_count == 1 and budget.remaining == 0
    assert not model.inventory_calls and not model.review_calls
    p.repair_turn.assert_not_called()


def test_same_failed_request_can_be_retried_and_cleared_without_losing_history():
    from storage.request_state import record_failed_input
    t, before = replay_state()
    record_failed_input(before, MUTATION, 'previous completion classification failure')
    model = replay_adapter()
    result = process_turn(turn_processor(t, model, retention_plan()), before, MUTATION)
    assert result.request_verified, result.reviews
    assert result.state.input_requests[0].status == 'resolved'
    assert before.input_requests[0].status == 'pending'
    assert len(result.state.input_requests) == 1
    assert not model.inventory_calls and not model.review_calls


@pytest.mark.parametrize('real_documents', [False, True])
def test_recorded_five_action_graph_saves_reads_and_restarts(tmp_path, real_documents):
    from main import Project
    from tests.test_v1867_regression import ready_project
    from tests.test_v1878_semantic_requests import semantic
    from core.request_planning import RequestAction
    from core.rule_catalog import expand_requirements
    from document.document_flow import document_status, approve_document
    p, _ = ready_project(tmp_path)
    t, s = replay_state()
    p._commit(s)
    model = replay_adapter()
    p.processor = turn_processor(t, model, retention_plan())
    p.processor.assess = None
    semantic(p, [RequestAction.model_validate(a) for a in FIX['request']['actions']])
    text = MUTATION + ' 변경된 보관 정책과 요청 취소 기능의 완료 기준과 기술 스택을 보여주고 기획서 상태도 알려줘.'
    if real_documents:
        result = p.chat(text)
    else:
        with patch('document.document_flow.generate_document', return_value={'status': 'pending', 'docx': 'test', 'pdf': 'test'}) as generate:
            result = p.chat(text)
        generate.assert_called_once()
    assert len(result['actions']) == 6  # Five user actions plus automatic generation.
    assert all(a['status'] == 'success' for a in result['actions']), result['message']
    assert '60일' in result['message'] and '30일' in result['message'] and 'React' in result['message']
    assert '취소 완료 일시' in result['message'] and '앞 단계가 완료되지 않아' not in result['message']
    assert not model.inventory_calls and not model.review_calls
    saved = p.template.export(p.read())
    assert saved['release_scope']['features'] == FIX['requirements']['release_scope']['features']
    assert not p.read().input_requests and not p.read().questions
    restarted = Project(tmp_path, 'V1867', p.template, p.processor)
    assert restarted.template.export(restarted.read()) == saved
    rules = json.loads(p.output_path.with_name(p.output_path.name.replace('_requirements.json', '_rules.json')).read_text(encoding='utf-8'))
    assert expand_requirements(rules) == saved
    if real_documents:
        from docx import Document
        from document.document_flow import document_paths
        import subprocess
        import shutil
        docx, pdf, _ = document_paths(p.output_path)
        word = Document(docx)
        content = '\n'.join([p.text for p in word.paragraphs] + [c.text for table in word.tables for row in table.rows for c in row.cells])
        assert '60일' in content and '30일' in content and '90일' not in content
        assert '결과가 표시되며 취소 완료 일시가 시스템에서 기록된다' in content
        if shutil.which('pdftotext'):
            pdf_text = subprocess.run(['pdftotext', '-layout', str(pdf), '-'], capture_output=True, check=True).stdout.decode('utf-8')
            assert '60일' in pdf_text and '30일' in pdf_text and '90일' not in pdf_text
        assert document_status(p.output_path)['status'] == 'pending'
        assert approve_document(p.output_path)['status'] == 'approved'
        assert document_status(restarted.output_path)['status'] == 'approved'


@pytest.mark.parametrize('path', [
    'data_rules.storage_and_management', 'data_rules.input_validation',
    'data_rules.error_and_integrity_handling', 'policies.eligibility_and_permissions',
    'policies.behavior_and_state_changes', 'overview.summary', 'user_problem.usage_context',
])
def test_non_feature_edit_uses_normal_review_once_without_completion_calls(path):
    t, _, c = initial_candidate([COMPLETE])
    before = c.state
    text = '새로운 명시 정책을 추가한다.'
    plan = TurnPlan(intent='requirements', operations=[TurnOperation(action='record', path=path, value=text, quotes=[text])])
    model = Adapter()
    p = turn_processor(t, model, plan)
    result = process_turn(p, before, text, budget=RecoveryBudget(0))
    assert result.request_verified, result.reviews
    assert result.state.cells[path].value == text
    assert not model.inventory_calls and not model.review_calls


@pytest.mark.parametrize('fault', ['wrong_change', 'missing_preservation', 'review_transport'])
def test_policy_scope_does_not_bypass_existing_semantic_validation(fault):
    t, before = replay_state()
    model = replay_adapter()
    if fault == 'review_transport':
        model.review_turn = Mock(side_effect=ConnectionError('unavailable'))
    else:
        model.review_turn = Mock(side_effect=lambda p: TurnReview(valid=False, issues=[fault], reviewed_targets=p['required_review_targets']))
    result = process_turn(turn_processor(t, model, retention_plan()), before, MUTATION, budget=RecoveryBudget(0))
    assert result.input_rejected and not result.request_verified
    assert t.export(result.state) == FIX['requirements']
    assert not model.inventory_calls and not model.review_calls


@pytest.mark.parametrize('path', ['behavior_and_value', 'done_criteria'])
@pytest.mark.parametrize('item_kind', ['row', 'public', 'alias', 'name'])
def test_scope_uses_stable_changed_feature_identity_and_reviewed_sentence(path, item_kind):
    t, _, c = initial_candidate()
    before = c.state.model_copy(deep=True)
    rid = next(iter(before.public_ids))
    c.state.cells[F + path + '@' + rid].value = COMPLETE if path == 'behavior_and_value' else [COMPLETE]
    c.row_aliases[('release_scope.features', 'new-alias')] = rid
    item = {'row': rid, 'public': 'FEAT-001', 'alias': 'new-alias', 'name': '처리'}[item_kind]
    policy = '기존 자료의 보관 기간은 60일로 변경한다.'
    text = policy + ' ' + TEXT
    coverage = [SourceCoverage(source_ref=0, facts=[CoverageFact(description=policy, disposition='represented', targets=[CoverageTarget(path='data_rules.storage_and_management')])]),
                SourceCoverage(source_ref=1, facts=[CoverageFact(description=TEXT, disposition='represented', targets=[CoverageTarget(path=F + path, item=item)])])]
    operations = [TurnOperation(action='extend', path=F + path, item=item, value=[COMPLETE] if path == 'done_criteria' else COMPLETE, quotes=[text])]
    selected, ids = turn_completion_scope(before, c, operations, coverage, text)
    assert selected == TEXT and ids == ['FEAT-001']


def test_evidence_only_change_is_not_a_new_feature_condition():
    t, _, c = initial_candidate([COMPLETE])
    before = c.state.model_copy(deep=True)
    rid = next(iter(before.public_ids))
    c.state.cells[F + 'done_criteria@' + rid].evidence = []
    assert turn_completion_scope(before, c, [], [], TEXT) == ('', [])


def test_explicit_feature_criterion_about_retention_is_still_in_scope():
    t, _, c = initial_candidate([COMPLETE])
    before = c.state.model_copy(deep=True)
    rid = next(iter(before.public_ids))
    criterion = '완료된 자료를 60일 뒤 삭제한다.'
    text = '처리 기능의 완료 기준에 완료된 자료를 60일 뒤 삭제한다는 조건을 추가해.'
    c.state.cells[F+'done_criteria@'+rid].value.append(criterion)
    op = TurnOperation(action='extend', path=F+'done_criteria', item=rid, value=[criterion], quotes=[text])
    selected, ids = turn_completion_scope(before, c, [op], [], text)
    assert selected == text and ids == ['FEAT-001']


def test_retention_change_already_reflected_in_feature_criterion_is_checked_without_duplication():
    t, _, c = initial_candidate(['완료된 자료는 90일 뒤 삭제된다.'])
    before = c.state.model_copy(deep=True)
    rid = next(iter(before.public_ids))
    text = '완료된 자료의 보관 기간을 90일에서 60일로 변경해.'
    criterion = '완료된 자료는 60일 뒤 삭제된다.'
    c.state.cells[F+'done_criteria@'+rid].value = [criterion]
    op = TurnOperation(action='replace', path=F+'done_criteria', item=rid, value=[criterion], quotes=[text])
    selected, ids = turn_completion_scope(before, c, [op], [], text)
    inv = CompletionInventory(segments=[SourceConditionSegment(source_ref=0, facts=[SourceCondition(
        claim='명시된 자료 삭제 기간', disposition='required', feature_ids=['FEAT-001'], quotes=[text], reason='이번에 변경하는 기존 기능 기준')])])
    model = Adapter(inv)
    snapshot = t.export(c.state)
    assert CompletionAuditor(model).audit(selected, snapshot, before=t.export(before), feature_ids=ids) == []
    assert snapshot['release_scope']['features'][0]['done_criteria'] == [criterion]


def test_deleted_feature_is_not_resurrected_by_audit():
    t, _, c = initial_candidate([COMPLETE])
    before = c.state.model_copy(deep=True)
    c.state.rows.clear()
    c.state.cells.clear()
    c.state.public_ids.clear()
    assert turn_completion_scope(before, c, [], [], TEXT) == ('', [])


def test_new_feature_scope_uses_candidate_aliases_and_does_not_recheck_existing_features():
    t, _, c = initial_candidate([COMPLETE])
    before = c.state.model_copy(deep=True)
    c.state.rows['R0002'] = Row(path='release_scope.features', label='새 처리')
    c.state.public_ids['R0002'] = 'FEAT-002'
    c.state.cells[F+'behavior_and_value@R0002'] = cell(TEXT)
    c.row_aliases[('release_scope.features', 'new')] = 'R0002'
    op = TurnOperation(action='record', path=F+'behavior_and_value', item='new', value=TEXT, quotes=[TEXT])
    assert turn_completion_scope(before, c, [op], [], TEXT) == (TEXT, ['FEAT-002'])


def test_audit_scope_cannot_bind_missing_conditions_to_other_active_features():
    from tests.test_v1880_completion_coverage import document
    model = Adapter(inventory(ids=('FEAT-002',)))
    from core.model_runtime import ModelError
    with pytest.raises(ModelError):
        CompletionAuditor(model, budget=RecoveryBudget(0)).audit(TEXT, document(), feature_ids=['FEAT-001'])
    assert not model.review_calls


@pytest.mark.parametrize('scope', [[], ['FEAT-999']])
def test_empty_effective_scope_needs_no_adapter_or_model_calls(scope):
    from tests.test_v1880_completion_coverage import document
    model = Adapter()
    model.completion_inventory = None
    assert CompletionAuditor(model).audit(TEXT, document(), feature_ids=scope) == []


@pytest.mark.parametrize('feature_name', ['自動清掃', '삭제 실행', '자료 정리', 'Record removal'])
def test_real_lifecycle_function_still_has_acceptance_coverage(feature_name):
    t, _, c = initial_candidate()
    rid = next(iter(c.state.public_ids))
    c.state.cells[F + 'name@' + rid].value = feature_name
    text = '자료 정리는 보관 기간이 지난 기록을 삭제하고 삭제 결과를 표시한다.'
    partial = '보관 기간이 지난 기록을 삭제한다.'
    c.state.cells[F + 'behavior_and_value@' + rid].value = partial
    c.state.cells[F + 'done_criteria@' + rid].value = [partial]
    before = c.state.model_copy(deep=True)
    c.state.cells[F + 'behavior_and_value@' + rid].value = text
    op = TurnOperation(action='extend', path=F+'behavior_and_value', item=rid, value=text, quotes=[text])
    selected, ids = turn_completion_scope(before, c, [op], [], text)
    inv = CompletionInventory(segments=[SourceConditionSegment(source_ref=0, facts=[
        SourceCondition(claim=claim, disposition='required', feature_ids=['FEAT-001'], quotes=[text], reason='명시된 정리 기능의 처리 결과')
        for claim in ('기간이 지난 기록 삭제', '결과 표시')])])
    model = Adapter(inv, respond=lambda p: receipt(inv, p['candidate_requirements'], missing=True))
    problems = CompletionAuditor(model).audit(selected, t.export(c.state), before=t.export(before), feature_ids=ids)
    assert [p['claim'] for p in problems] == ['결과 표시']


def test_mixed_policy_and_real_feature_edit_checks_only_feature_source_and_repairs_missing_result():
    t, _, c = initial_candidate()
    before = c.state
    rid = next(iter(before.public_ids))
    before.cells[F+'behavior_and_value@'+rid].value = PARTIAL
    policy = '기록 보관 기간을 60일로 설정해.'
    text = policy + ' ' + TEXT
    model = Adapter(inventory(), respond=lambda p: receipt(inventory(), p['candidate_requirements'], missing=DISPLAY not in p['candidate_requirements']['release_scope']['features'][0]['done_criteria']))
    def review(p):
        return TurnReview(valid=True, issues=[], reviewed_targets=p['required_review_targets'], coverage=[
            SourceCoverage(source_ref=0, facts=[CoverageFact(description=policy, disposition='represented', targets=[CoverageTarget(path='data_rules.storage_and_management')])]),
            SourceCoverage(source_ref=1, facts=[CoverageFact(description=TEXT, disposition='represented', targets=[CoverageTarget(path=F+'behavior_and_value', item=rid)])])])
    model.review_turn = MethodType(lambda self, p: review(p), model)
    plan = TurnPlan(intent='requirements', operations=[
        TurnOperation(action='record', path='data_rules.storage_and_management', value='60일 보관한다.', quotes=[policy]),
        TurnOperation(action='extend', path=F+'behavior_and_value', item=rid, value=TEXT, quotes=[text])])
    p = turn_processor(t, model, plan)
    p._enable_turn_repair = True
    from core.planning_schema import TurnRepair
    p.repair_turn = Mock(return_value=TurnRepair(additions=[TurnOperation(action='extend', path=F+'done_criteria', item=rid, value=[DISPLAY], quotes=[TEXT])]))
    result = process_turn(p, before, text, budget=RecoveryBudget(5))
    assert result.request_verified, result.reviews
    assert result.state.cells['data_rules.storage_and_management'].value == '60일 보관한다.'
    assert t.export(result.state)['release_scope']['features'][0]['done_criteria'] == [PARTIAL, DISPLAY]
    assert all(p['source_text'] == TEXT for p in model.inventory_calls)
    assert len(model.inventory_calls) == 1 and len(model.review_calls) == 2
