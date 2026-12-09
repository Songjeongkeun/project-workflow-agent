"""Acceptance-role coverage: source evidence, many-to-many and safe repairs."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from pydantic import ValidationError

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState, Template, CoverageTarget
from extraction.completion_coverage import (
    CompletionAuditor, CompletionInventory, SourceConditionSegment, SourceCondition,
    CompletionCoverageReview, CompletionReceipt, CriterionBinding, SupplementalCondition,
    condition_records, inventory_errors, receipt_errors, features, supported,
)

TEXT = '처리 기능은 상태를 변경하고 결과를 표시하며 완료 일시를 기록한다.'
PARTIAL = '상태를 변경하고 완료 일시를 기록한다.'
COMPLETE = '처리하면 상태가 바뀌고 결과가 화면에 보이며 완료 시각이 저장된다.'
DISPLAY = '처리 결과가 화면에 표시된다.'
F = 'release_scope.features.'


def document(criteria=None):
    return {'release_scope': {'features': [
        {'id': 'FEAT-001', 'name': '처리', 'included_in_release': True,
         'behavior_and_value': TEXT, 'done_criteria': list(criteria or [PARTIAL])},
        {'id': 'FEAT-002', 'name': '조회', 'included_in_release': True,
         'behavior_and_value': '권한에 따라 조회한다.', 'done_criteria': ['자기 기록을 조회한다.']}]},
        'policies': {'eligibility_and_permissions': '본인 기록만 조회한다.'}}


def inventory(text=TEXT, disposition='required', ids=('FEAT-001',)):
    return CompletionInventory(segments=[SourceConditionSegment(source_ref=n, facts=[SourceCondition(
        claim=claim, disposition=disposition, feature_ids=list(ids), quotes=[segment], reason='직접 명시한 조건')
        for claim in (['상태 변경', '결과 표시', '일시 기록'] if n == 0 else ['추가 조건'])])
        for n, segment in enumerate(review_segments(text))])


def receipt(inv, doc, *, missing=False):
    checks=[]
    for fact in condition_records(inv):
        omitted = missing and fact['claim'] == '결과 표시'
        required = fact['disposition'] == 'required'
        checks.append(CompletionReceipt(fact_id=fact['fact_id'],
            decision='missing' if omitted else ('covered' if required else 'not_required'),
            bindings=[] if omitted or not required else [CriterionBinding(feature_id=fid,
                criterion_index=(features(doc)[fid]['done_criteria'].index(DISPLAY)
                    if fact['claim']=='결과 표시' and DISPLAY in features(doc)[fid]['done_criteria'] else 0),
                criterion_quote=(DISPLAY if fact['claim']=='결과 표시' and DISPLAY in features(doc)[fid]['done_criteria']
                    else features(doc)[fid]['done_criteria'][0])) for fid in fact['feature_ids']],
            missing_feature_ids=fact['feature_ids'] if omitted else [],
            source_quotes=fact['quotes'], reason='명시 결과가 기준에 없음' if omitted else '원문 의미 대조'))
    return CompletionCoverageReview(checks=checks)


class Adapter:
    supports_completion_coverage=True
    def __init__(self, inv=None, respond=None):
        self.inv=inv or inventory(); self.inventory_calls=[]; self.review_calls=[]
        self.respond=respond
    def review_turn(self,payload):
        from core.planning_schema import TurnReview
        return TurnReview(valid=True,issues=[],reviewed_targets=payload['required_review_targets'])
    def completion_inventory(self,payload):
        self.inventory_calls.append(deepcopy(payload));return self.inv.model_copy(deep=True)
    def review_completion_coverage(self,payload):
        self.review_calls.append(deepcopy(payload))
        if self.respond:return self.respond(payload)
        return receipt(self.inv,payload['candidate_requirements'])


def test_partial_compound_result_is_missing_despite_complete_description():
    d=document();model=Adapter(respond=lambda p:receipt(inventory(),p['candidate_requirements'],missing=True))
    original=deepcopy(d);problems=CompletionAuditor(model).audit(TEXT,d)
    assert [p['claim'] for p in problems]==['결과 표시']
    assert problems[0]['feature_ids']==['FEAT-001']
    assert d==original and 'candidate_requirements' not in model.inventory_calls[0]
    assert 'done_criteria' not in str(model.inventory_calls[0])


def test_inventory_is_independent_of_candidate_and_reused_only_with_same_source_scope():
    m=Adapter();a=CompletionAuditor(m);d=document([COMPLETE])
    assert a.audit(TEXT,d)==[]
    assert a.audit(TEXT,d)==[]
    assert len(m.inventory_calls)==len(m.review_calls)==1
    d['release_scope']['features'][0]['done_criteria']=[COMPLETE+' 기존 값은 유지한다.']
    a.audit(TEXT,d)
    assert len(m.inventory_calls)==1 and len(m.review_calls)==2
    d['release_scope']['features'][0]['name']='다른 처리'
    a.audit(TEXT,d)
    assert len(m.inventory_calls)==2


def test_many_facts_may_share_one_semantically_equivalent_criterion():
    d=document([COMPLETE]);inv=inventory();r=receipt(inv,d)
    assert not receipt_errors(r,condition_records(inv),review_segments(TEXT),features(d))
    assert CompletionAuditor(Adapter(inv)).audit(TEXT,d)==[]


def test_one_fact_may_use_multiple_criteria_and_multiple_features():
    d=document([PARTIAL,'결과를 표시한다.']);inv=inventory(ids=('FEAT-001','FEAT-002'))
    r=receipt(inv,d)
    r.checks[0].bindings.append(CriterionBinding(feature_id='FEAT-001',criterion_index=1,criterion_quote='결과를 표시한다.'))
    assert not receipt_errors(r,condition_records(inv),review_segments(TEXT),features(d))


@pytest.mark.parametrize('mutation', ['missing_segment','duplicate_segment','unknown_ref','empty_facts','bad_quote','empty_quote','unknown_feature','empty_feature','duplicate_feature','empty_claim','empty_reason','duplicate_fact'])
def test_invalid_source_inventory_cannot_be_accepted(mutation):
    inv=inventory();row=inv.segments[0];fact=row.facts[0]
    if mutation=='missing_segment':inv.segments=[]
    elif mutation=='duplicate_segment':inv.segments.append(row.model_copy(deep=True))
    elif mutation=='unknown_ref':row.source_ref=99
    elif mutation=='empty_facts':row.facts=[]
    elif mutation=='bad_quote':fact.quotes=['원문에 없는 정책']
    elif mutation=='empty_quote':fact.quotes=[]
    elif mutation=='unknown_feature':fact.feature_ids=['FEAT-999']
    elif mutation=='empty_feature':fact.feature_ids=[]
    elif mutation=='duplicate_feature':fact.feature_ids=['FEAT-001','FEAT-001']
    elif mutation=='empty_claim':fact.claim=' '
    elif mutation=='empty_reason':fact.reason=' '
    elif mutation=='duplicate_fact':row.facts.append(fact.model_copy(deep=True))
    assert inventory_errors(inv,review_segments(TEXT),features(document()),{})


@pytest.mark.parametrize('mutation', ['missing_receipt','duplicate_receipt','unknown_fact','wrong_feature','wrong_index','negative_index','fake_quote','partial_quote','duplicate_binding','bad_source','no_source','no_reason','missing_without_target','covered_with_missing','extra_missing_feature','missing_target_not_covered','unexpected_binding'])
def test_invalid_coverage_receipts_never_pass(mutation):
    inv=inventory(ids=('FEAT-001','FEAT-002'));d=document();r=receipt(inv,d);c=r.checks[0]
    if mutation=='missing_receipt':r.checks.pop()
    elif mutation=='duplicate_receipt':r.checks.append(c.model_copy(deep=True))
    elif mutation=='unknown_fact':c.fact_id='S99-F99'
    elif mutation=='wrong_feature':c.bindings[0].feature_id='FEAT-999'
    elif mutation=='wrong_index':c.bindings[0].criterion_index=99
    elif mutation=='negative_index':c.bindings[0].criterion_index=-1
    elif mutation=='fake_quote':c.bindings[0].criterion_quote=COMPLETE
    elif mutation=='partial_quote':c.bindings[0].criterion_quote='상태'
    elif mutation=='duplicate_binding':c.bindings.append(c.bindings[0].model_copy(deep=True))
    elif mutation=='bad_source':c.source_quotes=['다른 원문']
    elif mutation=='no_source':c.source_quotes=[]
    elif mutation=='no_reason':c.reason=' '
    elif mutation=='missing_without_target':c.decision='missing';c.missing_feature_ids=[]
    elif mutation=='covered_with_missing':c.missing_feature_ids=['FEAT-001']
    elif mutation=='extra_missing_feature':c.decision='missing';c.missing_feature_ids=['FEAT-999']
    elif mutation=='missing_target_not_covered':c.decision='missing';c.bindings=[];c.missing_feature_ids=['FEAT-001']
    else:c.decision='uncertain'
    assert receipt_errors(r,condition_records(inv),review_segments(TEXT),features(d))


def test_true_integer_indices_reject_booleans():
    with pytest.raises(ValidationError):CriterionBinding(feature_id='FEAT-001',criterion_index=True,criterion_quote=PARTIAL)
    with pytest.raises(ValidationError):SourceConditionSegment(source_ref=False,facts=[])


@pytest.mark.parametrize('disposition', ['other','undecided','withdrawn'])
def test_global_policy_unsettled_or_removed_conditions_do_not_create_criteria(disposition):
    text='이번 보관 정책만 변경하고 이미 삭제한 조건은 복구하지 않는다.'
    inv=inventory(text,disposition,ids=());m=Adapter(inv);d=document();old=deepcopy(d)
    assert CompletionAuditor(m).audit(text,d,before=old)==[]
    assert d==old


def test_source_and_coverage_classification_disagreement_is_not_silently_accepted():
    inv=inventory();m=Adapter(inv)
    def review(p):
        r=receipt(inv,p['candidate_requirements'])
        r.checks[0].decision='not_required';r.checks[0].bindings=[]
        r.checks[0].reason='설명에 있으므로 기준에 불필요하다고 주장'
        return r
    m.respond=review;b=RecoveryBudget(2)
    with pytest.raises(ModelError,match='독립 판단'):CompletionAuditor(m,budget=b).audit(TEXT,document())
    assert len(m.inventory_calls)==2 and len(m.review_calls)==2 and b.remaining==1


def test_independent_source_reclassification_can_correct_overbroad_global_inventory():
    text='전체 데이터의 보관 기간은 30일이다.'
    first=inventory(text);other=inventory(text,'other',ids=());m=Adapter(first)
    def reconsider(p):
        m.inventory_calls.append(deepcopy(p));return other if 'classification_disputes' in p else first
    m.completion_inventory=reconsider
    def review(p):
        inv=other if p['source_conditions'][0]['disposition']=='other' else first
        r=receipt(inv,p['candidate_requirements'])
        for c in r.checks:c.decision='not_required';c.bindings=[]
        return r
    m.respond=review
    assert CompletionAuditor(m).audit(text,document())==[]
    assert len(m.inventory_calls)==len(m.review_calls)==2


def test_uncertain_audit_blocks_instead_of_fabricating_criteria():
    inv=inventory();m=Adapter(inv)
    def review(p):
        r=receipt(inv,p['candidate_requirements']);r.checks[0].decision='uncertain';r.checks[0].bindings=[];return r
    m.respond=review;d=document();old=deepcopy(d)
    problems=CompletionAuditor(m).audit(TEXT,d)
    assert problems[0]['decision']=='uncertain' and problems[0]['feature_ids']==[]
    assert d==old


def test_inventory_missing_fact_can_be_reported_by_independent_review():
    inv=inventory();inv.segments[0].facts.pop(1);d=document();r=receipt(inv,d)
    condition=SourceCondition(claim='결과 표시',disposition='required',feature_ids=['FEAT-001'],quotes=[TEXT],reason='원문에서 별도로 명시')
    extra=CompletionReceipt(fact_id='E0',decision='missing',bindings=[],missing_feature_ids=['FEAT-001'],source_quotes=[TEXT],reason='설명에만 있음')
    r.additional_conditions=[SupplementalCondition(source_ref=0,condition=condition,check=extra)]
    m=Adapter(inv,respond=lambda p:r)
    problems=CompletionAuditor(m).audit(TEXT,d)
    assert [p['claim'] for p in problems]==['결과 표시']


@pytest.mark.parametrize('problem', ['quote','id','target','duplicate','contradictory'])
def test_supplemental_conditions_are_source_bound_and_cannot_invent_targets(problem):
    inv=inventory();inv.segments[0].facts.pop(1);d=document();r=receipt(inv,d)
    cond=SourceCondition(claim='결과 표시',disposition='required',feature_ids=['FEAT-001'],quotes=[TEXT],reason='명시')
    check=CompletionReceipt(fact_id='E0',decision='missing',bindings=[],missing_feature_ids=['FEAT-001'],source_quotes=[TEXT],reason='없음')
    extra=SupplementalCondition(source_ref=0,condition=cond,check=check);r.additional_conditions=[extra]
    if problem=='quote':cond.quotes=['추측한 원문']
    elif problem=='id':check.fact_id='E99'
    elif problem=='target':cond.feature_ids=['FEAT-999']
    elif problem=='contradictory':check.decision='not_required';check.missing_feature_ids=[]
    else:r.additional_conditions.append(extra.model_copy(deep=True))
    assert receipt_errors(r,condition_records(inv),review_segments(TEXT),features(d))


def test_audit_transport_failure_uses_shared_budget_and_never_returns_clean_result():
    m=Adapter();m.completion_inventory=Mock(side_effect=ConnectionError('network unavailable'));b=RecoveryBudget(0)
    with pytest.raises(ConnectionError):CompletionAuditor(m,budget=b).audit(TEXT,document())
    assert m.completion_inventory.call_count==1 and not m.review_calls


def test_dynamic_mock_does_not_opt_into_new_model_calls():
    m=Mock();assert not supported(m)
    assert CompletionAuditor(m).audit(TEXT,document())==[];m.assert_not_called()


def test_no_features_require_no_model_calls():
    m=Adapter();assert CompletionAuditor(m).audit(TEXT,{'release_scope':{'features':[]}})==[]
    assert not m.inventory_calls and not m.review_calls


def test_standard_adapter_uses_review_role_for_both_stages_and_same_sonnet_setting():
    from planning_agent import ClaudeExtractor
    from core.claude_runtime import ClaudeSettings
    model=ClaudeExtractor.__new__(ClaudeExtractor)
    with patch.object(model,'request',return_value=None) as call:
        model.completion_inventory({});assert call.call_args.kwargs['review'] is True
        assert call.call_args.args[2] is CompletionInventory
        model.review_completion_coverage({});assert call.call_args.kwargs['review'] is True
        assert call.call_args.args[2] is CompletionCoverageReview
    settings=ClaudeSettings('claude-test-sonnet','claude-test-sonnet')
    assert settings.select(False)==settings.select(True)


def initial_candidate(criteria=None):
    from extraction.structured_initial import StructuredDraft,StructuredField,inspect_candidate
    t=Template(Path(__file__).resolve().parents[1]/'templates'/'planning-template.json')
    d=StructuredDraft(fields=[StructuredField(path=F+'name',local_key='action',value='처리',quotes=[TEXT]),
        StructuredField(path=F+'behavior_and_value',local_key='action',value=TEXT,quotes=[TEXT]),
        StructuredField(path=F+'included_in_release',local_key='action',value=True,quotes=[TEXT]),
        StructuredField(path=F+'done_criteria',local_key='action',value=criteria or [PARTIAL],quotes=[TEXT])])
    candidate,report=inspect_candidate(t,ProjectState(),d,Source(TEXT),0,len(TEXT))
    assert not report.issues
    return t,d,candidate


def test_initial_full_review_cannot_accept_description_only_coverage():
    from extraction.semantic_reviewer import SemanticReviewer
    from extraction.structured_contracts import CoverageVerdict
    t,d,candidate=initial_candidate();inv=inventory()
    m=Adapter(inv,respond=lambda p:receipt(inv,p['candidate_requirements'],missing=True))
    m.supports_scoped_semantic_review=True
    reviewer=SemanticReviewer(m,t,t.fields,TEXT,0,{'previous_context':'','identities':{}},RecoveryBudget(),None)
    with patch.object(reviewer,'call_review',return_value=CoverageVerdict(valid=True,issues=[],coverage=[])):
        verdict=reviewer.full_review(candidate,d)
    assert not verdict.valid
    assert verdict.issues[0].kind=='classification'
    target=verdict.issues[0].targets[0]
    assert target.path==F+'done_criteria' and target.local_key=='action'


def test_repaired_criteria_are_reaudited_with_cached_source_inventory():
    from extraction.semantic_reviewer import SemanticReviewer
    from extraction.structured_contracts import CoverageVerdict
    t,d,candidate=initial_candidate();inv=inventory()
    m=Adapter(inv,respond=lambda p:receipt(inv,p['candidate_requirements'],missing=(COMPLETE not in p['candidate_requirements']['release_scope']['features'][0]['done_criteria'])))
    m.supports_scoped_semantic_review=True
    reviewer=SemanticReviewer(m,t,t.fields,TEXT,0,{'previous_context':'','identities':{}},RecoveryBudget(),None)
    with patch.object(reviewer,'call_review',return_value=CoverageVerdict(valid=True,issues=[],coverage=[])):
        assert not reviewer.full_review(candidate,d).valid
        t,new_draft,repaired=initial_candidate([PARTIAL,COMPLETE])
        assert reviewer.full_review(repaired,new_draft,final=True).valid
    assert len(m.inventory_calls)==1 and len(m.review_calls)==2


def test_actual_initial_correction_path_adds_only_missing_criterion():
    from extraction.structured_initial import ingest_initial
    from extraction.structured_contracts import StructuredPatch, StructuredField
    from tests.test_stage3_semantic_review import coverage_from_request,recheck_response
    t,d,_=initial_candidate();inv=inventory()
    class InitialAdapter(Adapter):
        supports_scoped_semantic_review=True
        supports_field_semantic_audit=False
        def structured_extract(self,p):return d.model_copy(deep=True)
        def structured_review(self,p):
            if p['review_phase']=='recheck':return recheck_response(p)
            return coverage_from_request(p)
        def structured_correct(self,p):
            return StructuredPatch(upsert=[StructuredField(path=F+'done_criteria',local_key='action',
                value=[PARTIAL,DISPLAY],quotes=[TEXT])])
    m=InitialAdapter(inv,respond=lambda p:receipt(inv,p['candidate_requirements'],
        missing=DISPLAY not in p['candidate_requirements']['release_scope']['features'][0]['done_criteria']))
    base=ProjectState();processor=SimpleNamespace(model=m,template=t,fields=t.fields)
    result=ingest_initial(processor,base,TEXT,budget=RecoveryBudget(5))
    assert result.source_review_verified,result.reviews
    feature=t.export(result.state)['release_scope']['features'][0]
    assert feature['done_criteria']==[PARTIAL,DISPLAY]
    assert feature['behavior_and_value']==TEXT and base==ProjectState()
    assert len(m.inventory_calls)==1 and len(m.review_calls)==2


def turn_processor(t,model,plan):
    from planning_agent import build_processor
    from core.planning_schema import TurnReview
    processor=build_processor(t,Mock(),plan_turn=Mock(return_value=plan),
        review_turn=model.review_turn,
        require_semantic_audits=False,require_quality_audits=False)
    processor.model=model
    return processor


def test_actual_update_repair_can_add_criterion_outside_original_write_target():
    from updates.answer_flow import process_turn
    from core.planning_schema import TurnPlan,TurnOperation,TurnRepair
    t,_,candidate=initial_candidate();before=candidate.state;rid=next(iter(before.public_ids))
    before.cells[F+'behavior_and_value@'+rid].value=PARTIAL
    context='직원이 사무실에서 사용한다.';text=TEXT+' '+context
    inv=inventory(TEXT)
    m=Adapter(inv,respond=lambda p:receipt(inv,p['candidate_requirements'],
        missing=DISPLAY not in p['candidate_requirements']['release_scope']['features'][0]['done_criteria']))
    plan=TurnPlan(intent='requirements',operations=[TurnOperation(action='record',path='user_problem.usage_context',value=context,quotes=[context]),
        TurnOperation(action='extend',path=F+'behavior_and_value',item=rid,value=TEXT,quotes=[TEXT])])
    processor=turn_processor(t,m,plan)
    processor._enable_turn_repair=True
    processor.repair_turn=Mock(return_value=TurnRepair(additions=[TurnOperation(action='extend',path=F+'done_criteria',item=rid,value=[DISPLAY],quotes=[TEXT])]))
    result=process_turn(processor,before,text,budget=RecoveryBudget(5))
    assert result.request_verified,result.reviews
    out=t.export(result.state);assert out['release_scope']['features'][0]['done_criteria']==[PARTIAL,DISPLAY]
    assert out['user_problem']['usage_context']==context
    allowed=processor.repair_turn.call_args.args[0]['allowed_targets']
    assert {'path':F+'done_criteria','item':rid} in allowed
    assert t.export(before)['release_scope']['features'][0]['done_criteria']==[PARTIAL]
    assert len(m.inventory_calls)==1 and len(m.review_calls)==2


def test_actual_update_deletion_does_not_resurrect_historical_display_condition():
    from updates.answer_flow import process_turn
    from core.planning_schema import TurnPlan,TurnOperation
    t,_,candidate=initial_candidate([PARTIAL,DISPLAY]);before=candidate.state;rid=next(iter(before.public_ids))
    text='처리 기능의 결과 표시 조건만 삭제해. 상태 변경과 완료 일시 기록은 유지해.'
    seg=review_segments(text)
    inv=CompletionInventory(segments=[
        SourceConditionSegment(source_ref=0,facts=[SourceCondition(claim='결과 표시 삭제',disposition='withdrawn',feature_ids=['FEAT-001'],quotes=[seg[0]],reason='이번 입력에서 명시 삭제')]),
        SourceConditionSegment(source_ref=1,facts=[SourceCondition(claim='상태 변경과 일시 기록',disposition='required',feature_ids=['FEAT-001'],quotes=[seg[1]],reason='유지할 조건')])])
    model=Adapter(inv)
    plan=TurnPlan(intent='requirements',operations=[TurnOperation(action='replace',path=F+'done_criteria',item=rid,value=[PARTIAL],quotes=[text])])
    result=process_turn(turn_processor(t,model,plan),before,text)
    assert result.request_verified,result.reviews
    assert t.export(result.state)['release_scope']['features'][0]['done_criteria']==[PARTIAL]
    assert TEXT not in str(model.inventory_calls[0])


def test_actual_noop_keeps_requirements_when_coverage_is_satisfied():
    from updates.answer_flow import process_turn
    from core.planning_schema import TurnPlan
    t,_,candidate=initial_candidate([COMPLETE]);before=candidate.state;model=Adapter()
    result=process_turn(turn_processor(t,model,TurnPlan(intent='requirements',operations=[])),before,TEXT)
    assert result.request_verified,result.reviews
    assert t.export(result.state)==t.export(before)
    assert not model.inventory_calls and not model.review_calls


def test_actual_update_audit_failure_never_commits_candidate():
    from updates.answer_flow import process_turn
    from core.planning_schema import TurnPlan,TurnOperation
    t,_,candidate=initial_candidate();before=candidate.state;model=Adapter()
    model.completion_inventory=Mock(side_effect=ConnectionError('unavailable'))
    text='처리 결과를 별도 화면에도 표시한다.'
    rid=next(iter(before.public_ids))
    plan=TurnPlan(intent='requirements',operations=[TurnOperation(action='extend',path=F+'behavior_and_value',item=rid,value=text,quotes=[text])])
    result=process_turn(turn_processor(t,model,plan),before,text,budget=RecoveryBudget(0))
    assert result.input_rejected and not result.request_verified
    assert t.export(result.state)==t.export(before)


def test_read_and_clarification_paths_do_not_call_completion_models(tmp_path):
    from tests.test_v1867_regression import ready_project
    p,_=ready_project(tmp_path);m=Adapter();p.processor.model=m
    before=p.state_path.read_bytes();output=p.chat('보관 정책과 기술 스택을 보여줘.')
    assert 'React' in output['message'] and p.state_path.read_bytes()==before
    assert not m.inventory_calls and not m.review_calls


def test_actual_managed_graph_audit_failure_blocks_document_and_preserves_approval(tmp_path):
    from tests.test_v1867_regression import ready_project
    from tests.test_v1878_semantic_requests import semantic
    from core.request_planning import RequestAction
    from core.planning_schema import TurnPlan,TurnOperation
    from document.document_flow import approve_document,document_status
    p,_=ready_project(tmp_path)
    from tests.test_v1878_decisions_and_documents import ready
    ready(p);approve_document(p.output_path);old=p.output_path.read_bytes()
    context='처리 결과를 별도 화면에도 표시한다.';statement='처리 결과를 별도 화면에도 표시하도록 추가해 줘.';generation='기획서를 생성해 줘.'
    semantic(p,[RequestAction(action='requirements',source_text=statement),RequestAction(action='generate-document',source_text=generation,depends_on=[0])])
    m=Adapter();m.completion_inventory=Mock(side_effect=ConnectionError('test unavailable'))
    p.processor.model=m
    rid=next(r for r,row in p.read().rows.items() if row.path=='release_scope.features')
    p.processor.plan_turn=Mock(return_value=TurnPlan(intent='requirements',operations=[TurnOperation(action='extend',path=F+'behavior_and_value',item=rid,value=context,quotes=[statement])]))
    p.processor.review_turn=m.review_turn
    with patch('document.document_flow.generate_document') as generate:
        result=p.chat(statement+' '+generation)
    generate.assert_not_called()
    assert p.output_path.read_bytes()==old
    assert document_status(p.output_path)['status']=='approved'
    assert p.read().input_requests and any(a['status']!='success' for a in result['actions'])


def test_actual_managed_graph_noop_audit_preserves_approved_document(tmp_path):
    from tests.test_v1867_regression import ready_project
    from tests.test_v1878_semantic_requests import semantic
    from core.request_planning import RequestAction
    from core.planning_schema import TurnPlan
    from document.document_flow import approve_document,document_status
    p,_=ready_project(tmp_path)
    from tests.test_v1878_decisions_and_documents import ready
    ready(p);approve_document(p.output_path);old=p.output_path.read_bytes()
    statement='확정된 기술 선택은 그대로 유지해 줘.'
    semantic(p,[RequestAction(action='requirements',source_text=statement)])
    inv=inventory(statement,'other',ids=());m=Adapter(inv)
    p.processor.model=m;p.processor.plan_turn=Mock(return_value=TurnPlan(intent='requirements',operations=[]));p.processor.review_turn=m.review_turn
    with patch('document.document_flow.generate_document') as generate:
        result=p.chat(statement)
    assert all(a['status']=='success' for a in result['actions']),result['message']
    generate.assert_not_called();assert p.output_path.read_bytes()==old
    assert document_status(p.output_path)['status']=='approved'
    assert not m.inventory_calls and not m.review_calls


@pytest.mark.parametrize('method', ['completion_inventory','review_completion_coverage'])
def test_opted_in_adapter_without_required_method_fails_closed(method):
    m=Adapter();setattr(m,method,None)
    with pytest.raises(ModelError,match='어댑터'):CompletionAuditor(m).audit(TEXT,document())
    assert not m.inventory_calls and not m.review_calls


def test_opted_in_legacy_review_adapter_also_requires_completion_receipts():
    from extraction.semantic_reviewer import SemanticReviewer
    from extraction.structured_contracts import StructuredVerdict
    t,d,candidate=initial_candidate();inv=inventory()
    m=Adapter(inv,respond=lambda p:receipt(inv,p['candidate_requirements'],missing=True))
    m.structured_review=lambda p:StructuredVerdict(valid=True,issues=[])
    reviewer=SemanticReviewer(m,t,t.fields,TEXT,0,{'previous_context':'','identities':{}},RecoveryBudget(),None)
    result=reviewer.review(candidate,d)
    assert not result.valid and result.issues[0].targets[0].path==F+'done_criteria'


def test_erroneous_mapper_demotion_can_recover_without_changing_normal_criteria():
    inv=inventory();d=document([COMPLETE]);m=Adapter(inv)
    def review(p):
        r=receipt(inv,p['candidate_requirements'])
        if not p.get('classification_recheck'):
            r.checks[0].decision='not_required';r.checks[0].bindings=[];r.checks[0].reason='첫 검토의 잘못된 분류'
        return r
    m.respond=review;original=deepcopy(d)
    assert CompletionAuditor(m).audit(TEXT,d)==[]
    assert d==original and len(m.inventory_calls)==len(m.review_calls)==2


def test_old_review_version_cannot_generate_as_if_new_audit_passed(tmp_path):
    from tests.test_v1867_regression import ready_project
    from tests.test_v1878_decisions_and_documents import ready
    from document.document_flow import approve_document,document_status
    from proposals.proposal_flow import handoff_status
    p,_=ready_project(tmp_path);state=ready(p);state.source_review_version='18.20';p._commit(state)
    approve_document(p.output_path);before=p.output_path.read_bytes();m=Adapter();p.processor.model=m
    with patch('document.document_flow.generate_document') as generate:
        result=p.chat('/generate-document')
    generate.assert_not_called()
    assert any(a['status']!='success' for a in result['actions'])
    assert handoff_status(p.template,p.read())['status']=='semantic_review_required'
    assert document_status(p.output_path)['status']=='approved' and p.output_path.read_bytes()==before
    assert not m.inventory_calls and not m.review_calls


def test_destructive_criterion_repair_cannot_drop_original_normal_conditions():
    from updates.answer_flow import process_turn
    from core.planning_schema import TurnPlan,TurnOperation,TurnRepair
    t,_,candidate=initial_candidate();before=candidate.state;rid=next(iter(before.public_ids))
    before.cells[F+'behavior_and_value@'+rid].value=PARTIAL
    context='직원이 사무실에서 사용한다.';text=TEXT+' '+context
    inv=inventory(TEXT)
    def audit(p):
        d=p['candidate_requirements'];r=receipt(inv,d);criteria=d['release_scope']['features'][0]['done_criteria']
        for check,fact in zip(r.checks,condition_records(inv)):
            if fact['disposition']!='required':continue
            present=DISPLAY in criteria if fact['claim']=='결과 표시' else PARTIAL in criteria
            if not present:
                check.decision='missing';check.bindings=[];check.missing_feature_ids=['FEAT-001']
        return r
    m=Adapter(inv,respond=audit)
    plan=TurnPlan(intent='requirements',operations=[TurnOperation(action='record',path='user_problem.usage_context',value=context,quotes=[context]),
        TurnOperation(action='extend',path=F+'behavior_and_value',item=rid,value=TEXT,quotes=[TEXT])])
    processor=turn_processor(t,m,plan);processor._enable_turn_repair=True
    processor.repair_turn=Mock(return_value=TurnRepair(additions=[TurnOperation(action='replace',path=F+'done_criteria',item=rid,value=[DISPLAY],quotes=[TEXT])]))
    result=process_turn(processor,before,text,budget=RecoveryBudget(3))
    assert not result.request_verified and result.input_rejected
    assert t.export(result.state)==t.export(before)
    assert t.export(before)['release_scope']['features'][0]['done_criteria']==[PARTIAL]
