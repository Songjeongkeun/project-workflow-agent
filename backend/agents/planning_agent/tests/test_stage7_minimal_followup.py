# 실제 6단계 삭제 응답을 재생하고 후속 처리 회귀를 검사하며 신규 API는 호출하지 않는다.
import json
from copy import deepcopy
from pathlib import Path

import pytest

from core.model_runtime import RecoveryBudget
from core.planning_logic import TurnResult, Source, coverage_issues
from core.planning_schema import ProjectState, TurnPlan, TurnReview, Target, Question
from core.read_queries import stored_read_spec
from core.request_planning import RequestPlan, RequestAction, RequestReview
from extraction.field_audit import field_review_issues
from extraction.unified_validation import review_targets
from proposals.proposal_flow import digest
from questions.question_node import _question_request
from questions.simple_questions import PLAN_PROMPT, REVIEW_PROMPT
from tests.test_stage6_crud_integration import CRUDWireClient, unpack
from tests.test_parser_initial_integration import project, events
from updates.answer_flow import process_turn

FIX = json.loads((Path(__file__).parent/'fixtures/stage6_crud_recorded.json').read_text(encoding='utf-8'))


def baseline(tmp_path):
    client=CRUDWireClient()
    p=project(tmp_path,client)
    before=ProjectState.model_validate(FIX['delete_before_state'])
    assert p.template.export(before)==FIX['delete_before_document']
    p._commit(before)
    return p,client,before


def recorded_plan(name):
    return TurnPlan(intent='requirements',operations=FIX[name+'_plan_operations'])


def delete_candidate(p,before):
    p.processor.plan_turn=lambda _:recorded_plan('delete')
    seen=[]
    def review(payload):
        seen.append(payload)
        assert payload['candidate_requirements']==FIX['delete_after_document']
        assert set(payload['removed_targets'])==set(FIX['delete_review']['reviewed_targets'])
        return TurnReview.model_validate(FIX['delete_review'])
    p.processor.review_turn=review
    out=process_turn(p.processor,before,FIX['delete_text'],budget=RecoveryBudget(remaining=0))
    assert out.source_review_verified and not out.input_rejected, out.reviews
    assert len(seen)==1
    return out.state


def test_actual_first_rejected_delete_receipt_now_passes_without_retry(tmp_path):
    p,c,before=baseline(tmp_path)
    after=delete_candidate(p,before)
    assert p.template.export(after)==FIX['delete_after_document']
    assert review_targets(before,after)==set(FIX['delete_review']['reviewed_targets'])
    assert [x.model_dump(mode='json') for x in after.changes[len(before.changes):]]==FIX['delete_changes']
    assert p.read()==before


@pytest.mark.parametrize('bad',['incomplete_journal','still_present','partial_row','unknown_row'])
def test_whole_row_receipt_never_bypasses_exact_deletion_scope(tmp_path,bad):
    p,c,before=baseline(tmp_path); after=delete_candidate(p,before)
    receipt=TurnReview.model_validate(FIX['delete_review']);removed=set(receipt.reviewed_targets)
    rid=receipt.coverage[0].facts[0].targets[0].item
    if bad=='incomplete_journal':removed.pop()
    if bad=='still_present':after=before.model_copy(deep=True);after.cells[next(iter(removed))].value=None
    if bad=='partial_row':after.rows[rid]=before.rows[rid].model_copy(deep=True)
    if bad=='unknown_row':receipt.coverage[0].facts[0].targets[0].item='R9999'
    assert any(e.startswith('coverage_preservation_mismatch:') for e in coverage_issues(receipt,FIX['delete_text'],p.template,after,previous_state=before,removed_targets=removed,allow_deleted_rows=True))


@pytest.mark.parametrize('bad',['missing_authorization','wrong_quote','invalid_index','still_present'])
def test_whole_row_list_receipt_still_requires_valid_evidence(tmp_path,bad):
    p,c,before=baseline(tmp_path); after=delete_candidate(p,before)
    receipt=TurnReview.model_validate(FIX['delete_review']);removed=set(receipt.reviewed_targets)
    item=next(f for f in receipt.field_reviews if f.target.path.endswith('related_features'))
    if bad=='missing_authorization':removed.remove(Target(path=item.target.path,item=item.target.item).key())
    if bad=='wrong_quote':item.quotes=['없는 근거'];item.source_refs=[]
    if bad=='invalid_index':
        from core.planning_schema import ListItemReview
        item.items=[ListItemReview(input_index=50,status='removed',output_indices=[],reason='invalid')]
    if bad=='still_present':after.rows[item.target.item]=before.rows[item.target.item]
    errors=field_review_issues(receipt,FIX['delete_text'],p.template,before,before,after,include_proposed=True,optional_turn_targets=set(receipt.reviewed_targets),removed_targets=removed)
    assert errors


def test_retention_old_global_preservation_receipt_still_rejected_but_new_contract_passes(tmp_path):
    p,c,before=baseline(tmp_path)
    # Rebuild the earlier policy value only; other actual stored requirements are held fixed.
    key='data_rules.storage_and_management';before.cells[key].value=before.cells[key].value.replace('30일','45일')
    before.source_review_digest=digest(p.template.export(before))
    raw=TurnReview.model_validate(FIX['update_review'])
    p.processor.plan_turn=lambda _:recorded_plan('update')
    p.processor.review_turn=lambda _:raw
    old=process_turn(p.processor,before,FIX['update_text'],budget=RecoveryBudget(remaining=0))
    assert not old.source_review_verified
    # Only receipt representation changes, not the factual candidate or requested scope.
    adapted=raw.model_copy(deep=True)
    fact=next(f for entry in adapted.coverage for f in entry.facts if not f.targets)
    fact.disposition='not_requirement'
    p.processor.review_turn=lambda _:adapted
    new=process_turn(p.processor,before,FIX['update_text'],budget=RecoveryBudget(remaining=0))
    assert new.source_review_verified and review_targets(before,new.state)=={key},new.reviews
    assert '30일' in new.state.cells[key].value and '자동 삭제 대상에서 제외' in new.state.cells[key].value


@pytest.mark.parametrize('verified',[True,False])
def test_question_context_keeps_current_state_and_distinguishes_completed_mutation(tmp_path,verified):
    p,c,before=baseline(tmp_path);after=delete_candidate(p,before)
    payload,_=_question_request(p.template,after,before,p.template.export(after),[],FIX['delete_text'],verified_turn=verified)
    if verified:
        ctx=payload['verified_change_context']
        assert payload['user_message']=='' and ctx['completed_user_request']==FIX['delete_text']
        assert ctx['status']=='applied_and_verified' and len(ctx['changed_fields'])==6
        assert all(x['after'] is None and x['row_label']=='반환 확인 메모' for x in ctx['changed_fields'])
        assert '삭제된 행이 현재 requirements/targets에 없는 것은 정상' in PLAN_PROMPT and '삭제된 행이 현재 requirements/targets에 없는 것은 정상' in REVIEW_PROMPT
    else:
        assert 'verified_change_context' not in payload and payload['user_message']==FIX['delete_text']


def test_graph_delete_first_receipt_then_question_review_and_document(tmp_path):
    p,c,before=baseline(tmp_path)
    text=FIX['delete_text']
    c.handlers.update({
        'RequestPlan':lambda raw:RequestPlan(actions=[RequestAction(action='requirements',source_text=text)]),
        'RequestReview':lambda raw:RequestReview(valid=True,issues=[],reviewed_action_indices=[0]),
        'TurnPlan':lambda raw:recorded_plan('delete'),
        'TurnReview':lambda raw:FIX['delete_review'],
    })
    def inspect_context(raw):
        payload=unpack(raw)
        ctx=payload['verified_change_context']
        assert payload['user_message']=='' and ctx['completed_user_request']==text
        assert ctx['status']=='applied_and_verified' and len(ctx['changed_fields'])==6
        assert payload['requirements']==FIX['delete_after_document']
        assert not any(t.get('label')=='반환 확인 메모' for t in payload['targets'].values())
    def question_plan(raw):
        inspect_context(raw)
        return {'questions':[],'existing_updates':[],'queue_tiers':[]}
    def question_review(raw):
        inspect_context(raw)
        # A NEW mock review for the changed context, not a replay of the failed GPT review.
        return {'remove':[],'add':[],'cancel_closures':[],'blocking_issues':[], 'revise_existing':[], 'queue_tiers':[], 'invalid_draft_verdicts':[], 'source_gap_checks':[]}
    c.handlers['Plan']=question_plan;c.handlers['QuestionPatch']=question_review
    out=p.chat(text);after=p.read()
    assert out['actions'][0]['status']=='success',out
    assert p.template.export(after)==FIX['delete_after_document'] and not after.assessment_pending
    assert after.source_review_status=='verified' and not after.questions
    assert c.contracts==['RequestPlan','RequestReview','TurnPlan','TurnReview','Plan','QuestionPatch']
    from document.document_flow import document_status
    assert document_status(p.output_path)['status']=='pending'
    assert '인계가 가능' in p.chat('/handoff')['message']
    assert c.contracts==['RequestPlan','RequestReview','TurnPlan','TurnReview','Plan','QuestionPatch']


@pytest.mark.parametrize('text,kind',[('보관 정책 보여줘.','retention'),('데이터 항목 보여줘.','data'),('주요 기능 보여줘.','features'),('예외 처리 보여줘.','exceptions'),('권한 정책 알려줘.','permissions')])
def test_verified_simple_reads_use_zero_model_calls(tmp_path,text,kind):
    p,c,before=baseline(tmp_path)
    assert stored_read_spec(p.template,before,text)=={'kind':kind}
    files={f:f.read_bytes() for f in (p.state_path,p.output_path,p.rules_path)}
    result=p.chat(text)
    assert result['actions'][0]['status']=='success' and not c.calls
    assert all(f.read_bytes()==data for f,data in files.items())


@pytest.mark.parametrize('text',['보관 정책 바꿔줘.','데이터 항목을 삭제하고 예외 처리 보여줘.','권한 정책에서 부족한 부분 알려줘.','데이터 항목과 보관 정책 보여줘.','Q0001: 데이터 항목 보여줘.'])
def test_new_direct_read_does_not_swallow_mutations_or_evaluation(tmp_path,text):
    p,c,before=baseline(tmp_path)
    assert stored_read_spec(p.template,before,text) is None


def test_unresolved_question_review_is_not_ignored_after_successful_deletion(tmp_path):
    p,c,before=baseline(tmp_path)
    text=FIX['delete_text']
    c.handlers.update({
        'RequestPlan':lambda raw:RequestPlan(actions=[RequestAction(action='requirements',source_text=text)]),
        'RequestReview':lambda raw:RequestReview(valid=True,issues=[],reviewed_action_indices=[0]),
        'TurnPlan':lambda raw:recorded_plan('delete'),
        'TurnReview':lambda raw:FIX['delete_review'],
        # Actual recorded failure transformed only from internal Review to the existing wire patch.
        'QuestionPatch':lambda raw:{'remove':[],'add':[],'cancel_closures':[],
            'blocking_issues':[FIX['delete_question_review']['unresolved_reason']],
            'revise_existing':[],'queue_tiers':[],'invalid_draft_verdicts':[],'source_gap_checks':[]},
    })
    out=p.chat(text);after=p.read()
    assert p.template.export(after)==FIX['delete_after_document']
    assert after.source_review_status=='verified' and after.assessment_pending
    assert out['actions'][0]['status']!='success'
    from document.document_flow import document_status
    assert document_status(p.output_path)['status']!='pending'


@pytest.mark.parametrize('blocker',['active_question','unverified','pending_assessment'])
def test_new_simple_read_keeps_previous_readiness_gates(tmp_path,blocker):
    p,c,before=baseline(tmp_path)
    if blocker=='active_question':before.questions=[Question(id='Q0099',kind='clarify')]
    if blocker=='unverified':before.source_review_status='failed'
    if blocker=='pending_assessment':before.assessment_pending=True
    assert stored_read_spec(p.template,before,'보관 정책 보여줘.') is None
