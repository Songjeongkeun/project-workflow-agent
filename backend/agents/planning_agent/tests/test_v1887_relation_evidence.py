# 다중 원문 근거의 관계 증명과 원래 교정 권한 보존을 검증한다. 기록된 입력·응답은 실행 데이터로 그대로 유지한다.

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import json

import pytest
from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, review_segments, TurnResult
from core.planning_schema import Template, ProjectState, CoverageTarget
from core.user_response import verification_next_action, blocker_details, result_message
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import (StructuredDraft, StructuredPatch, StructuredField,
    CoverageVerdict, AccuracyVerdict, IssueAuditVerdict, StructuredVerdict, issue_id)
from extraction.semantic_validator import apply_assessments, _source_claim_matches
from extraction.semantic_reviewer import SemanticReviewer
from extraction.structured_initial import ingest_initial
from storage.request_state import record_failed_input
from tests.test_stage3_semantic_review import coverage_from_request, recheck_response

ROOT = Path(__file__).resolve().parents[1]
FIX = json.loads((ROOT/'tests/fixtures/v1887_leave_relation_replay.json').read_text(encoding='utf-8'))
LINK = 'data_rules.fields.related_features'

@pytest.fixture
def replay():
    t = Template(ROOT/'templates/planning-template.json')
    s = Source(FIX['source_text']); d = StructuredDraft.model_validate(FIX['draft'])
    candidate, report = inspect_candidate(t, ProjectState(), d, s, 0, len(s.text))
    assert not report.issues
    return SimpleNamespace(template=t, draft=report.normalized, candidate=candidate,
        segments=review_segments(s.text), verdict=CoverageVerdict.model_validate(FIX['combined']),
        audit=IssueAuditVerdict.model_validate(FIX['adjudicate']))

def assess(r, audit=None):
    return apply_assessments(audit or r.audit, r.verdict, r.template, r.draft, r.candidate.state, r.segments)

def test_recorded_confirmed_relation_keeps_only_original_write_target(replay):
    r = replay; out = assess(r)
    assert out.issues[0].targets == r.verdict.issues[0].targets
    assert issue_id(out.issues[0]) == issue_id(r.verdict.issues[0])
    assert len(out.issues[0].targets) == 1
    assert out.issues[0].targets[0].path == LINK
    
    c = r.audit.assessments[0]
    assert not _source_claim_matches(c.source_claim, set(c.source_indices), r.segments,
                                    original_refs={27})

@pytest.mark.parametrize('fault', ['fake_quote', 'unlocated_source', 'wrong_data_row',
                                   'no_original_anchor', 'uncertain', 'unsupported_kind'])
def test_unproven_or_uncertain_relation_never_gets_write_permission(replay, fault):
    r = replay; a = r.audit.model_copy(deep=True); c = a.assessments[0]
    if fault == 'fake_quote': c.source_claim += ' / 원문에 없는 문장'
    elif fault == 'unlocated_source':
        c.source_claim += ' / ' + r.segments[31]; c.source_indices.append(31)
    elif fault == 'wrong_data_row':
        c.locations = [CoverageTarget(path=LINK, item='R0021')]
    elif fault == 'no_original_anchor':
        c.source_claim = r.segments[6]; c.source_indices = [6]
    elif fault == 'uncertain': c.decision = 'uncertain'; c.basis = 'partial'
    elif fault == 'unsupported_kind':
        r.verdict.issues[0].kind = 'unsupported'
        c.issue_id = issue_id(r.verdict.issues[0])
    out = assess(r, a)
    assert not out.valid and out.issues and not out.issues[0].targets


def test_extra_source_number_alone_does_not_ground_multi_quote(replay):
    r = replay; a = r.audit.model_copy(deep=True)
    
    a.assessments[0].locations = [CoverageTarget(path=LINK, item='R0020')]
    assert not assess(r, a).issues[0].targets


def test_supporting_quote_cannot_replace_original_anchor():
    segments = ['대상 원문이다.', '보조 원문이다.', '무관한 원문이다.']
    assert _source_claim_matches(segments[0]+' / '+segments[1], {0,1}, segments,
                                original_refs={0}, supporting_refs={1})
    assert not _source_claim_matches(segments[1]+' / '+segments[2], {1,2}, segments,
                                    original_refs={0}, supporting_refs={1,2})
    assert not _source_claim_matches(segments[0]+' / '+segments[2], {0,2}, segments,
                                    original_refs={0}, supporting_refs={1})


class RecordedRelationAdapter:
    supports_scoped_semantic_review = True
    supports_field_semantic_audit = True
    supports_completion_coverage = False
    def __init__(self, submitted=None):
        from tests.initial_form_fixtures import RecordedSourceRefs
        self.corrections = []; self.adjudications = 0
        self.source_refs = RecordedSourceRefs(FIX['source_text'], submitted)
        original = CoverageVerdict.model_validate(FIX['combined']).issues
        self.issues = [self.source_refs.issue(i) for i in original]
        ids = {issue_id(a):issue_id(b) for a,b in zip(original,self.issues)}
        self.audit = IssueAuditVerdict.model_validate(FIX['adjudicate'])
        for check in self.audit.assessments:
            check.issue_id = ids[check.issue_id]
            check.source_indices = [self.source_refs.ref(i) for i in check.source_indices]
    def structured_extract(self, p): return StructuredDraft.model_validate(FIX['draft'])
    def structured_review(self, p):
        phase = p['review_phase']
        if phase == 'adjudicate':
            self.adjudications += 1
            return self.audit.model_copy(deep=True)
        if phase == 'recheck': return recheck_response(p)
        field = next(f for f in p['candidate_json']['data_rules']['fields'] if f['name']=='신청 일시')
        issues = [i.model_copy(deep=True) for i in self.issues] if 'FEAT-001' not in field['related_features'] else []
        if phase == 'coverage':
            return coverage_from_request(p, [i for i in issues if i.kind == 'missing'])
        out = (AccuracyVerdict(valid=not issues,issues=issues,missing_checks=[])
               if phase == 'accuracy' else coverage_from_request(p, issues))
        from extraction.structured_contracts import FieldAudit, FieldProblemReceipt
        problem = [i for i,f in enumerate(p['current_draft']) if issues and f['path']==LINK and f['local_key']=='신청 일시']
        out.field_audit = FieldAudit(supported=[i for i in range(len(p['current_draft'])) if i not in problem],
            problems=[FieldProblemReceipt(field_index=i,issue_indices=[0]) for i in problem],uncertain=[])
        return out
    def structured_correct(self, p):
        self.corrections.append(deepcopy(p))
        seg = review_segments(FIX['source_text'])
        return StructuredPatch(upsert=[StructuredField(path=LINK, local_key='신청 일시',
            value=None, feature_keys=['휴가 신청', '신청 내역 조회'], quotes=[seg[27]])])


def test_recorded_initial_relation_recovery_preserves_every_other_requirement(replay):
    r = replay; model = RecordedRelationAdapter(); events = []
    processor = SimpleNamespace(model=model, template=r.template, fields=r.template.fields)
    result = ingest_initial(processor, ProjectState(), FIX['source_text'], budget=RecoveryBudget(5),
                            trace=lambda e,d: events.append((e,d)))
    assert result.source_review_verified and not result.review_blocked, result.reviews
    assert len(model.corrections) == model.adjudications == 1
    assert not any(e == 'structured_semantic_adjudication_retry' for e,_ in events)
    before = r.template.export(r.candidate.state); after = r.template.export(result.state)
    field = next(f for f in before['data_rules']['fields'] if f['name']=='신청 일시')
    field['related_features'] = next(f for f in after['data_rules']['fields'] if f['name']=='신청 일시')['related_features']
    assert before == after
    assert set(field['related_features']) == {'FEAT-001','FEAT-005'}


def test_real_graph_document_generation_and_restart_after_relation_repair(tmp_path):
    from planning_agent import build_processor
    from tests.common_adapter_fixture import RecordedCommonAdapter
    from main import Project
    from core.request_planning import RequestPlan, RequestAction, RequestReview
    from core.rule_catalog import expand_requirements
    from document.document_flow import document_status, document_paths, approve_document
    from docx import Document
    from tests.initial_form_fixtures import recorded_form
    document = recorded_form(tmp_path, FIX['source_text'])
    class ManagedModel(RecordedRelationAdapter, RecordedCommonAdapter):
        supports_partitioned_initial = False
        def structured_extract(self, p):
            
            
            d = super().structured_extract(p)
            quote = review_segments(FIX['source_text'])[33]
            for key,area,choice in [('auth','인증','서버 관리 세션 기반 인증'),
                    ('access','권한 검사','FastAPI 역할별 API 접근 권한 검사')]:
                for leaf,value in [('area',area),('choice',choice)]:
                    d.fields.append(StructuredField(path='release_scope.tech_stack.'+leaf,
                        local_key=key,value=value,quotes=[quote]))
            return d
        def plan_request(self, p):
            return RequestPlan(actions=[RequestAction(action='requirements', source_text=p['source_text'])])
        def review_request(self, p):
            return RequestReview(valid=True, issues=[], reviewed_action_indices=[0])
    t = Template(ROOT/'templates/planning-template.json'); model = ManagedModel(submitted=document.text)
    model.runtime = SimpleNamespace(settings=SimpleNamespace(model='test-recorded',review_model='test-recorded'))
    processor = build_processor(t); processor.model = model
    processor.plan_request = model.plan_request; processor.review_request = model.review_request
    processor.assess = None; processor.suggest = None
    project = Project(tmp_path,'RELATION_FIRST',t,processor,diagnostics=True)
    result = project.chat(document)
    assert project.read().initial_input_status == 'accepted'
    assert project.read().initial_analysis_status == 'completed'
    assert project._registered_document(project.read()).raw == document.raw
    assert all(a['status']=='success' for a in result['actions']), result['message']
    assert project.read().source_review_status=='verified'
    saved = t.export(project.read())
    assert expand_requirements(json.loads(project.rules_path.read_text(encoding='utf-8'))) == saved
    assert t.export(Project(tmp_path,'RELATION_FIRST',t,processor).read()) == saved
    docx,pdf,_ = document_paths(project.output_path)
    doc = Document(docx)
    text = '\n'.join([p.text for p in doc.paragraphs]+[c.text for table in doc.tables for row in table.rows for c in row.cells])
    assert '휴가온' in text and '30일' in text and '신청 일시' in text
    assert pdf.read_bytes().startswith(b'%PDF-') and pdf.read_bytes().rstrip().endswith(b'%%EOF')
    assert document_status(project.output_path)['status']=='pending'
    assert approve_document(project.output_path)['status']=='approved'

@pytest.mark.parametrize('pending',[False,True])
def test_failure_guidance_only_advertises_available_retries(replay,pending):
    r=replay; state=r.candidate.state.model_copy(deep=True)
    state.source_review_status='failed'; state.source_review_issues=['독립 판단 보류']
    if pending: record_failed_input(state,FIX['source_text'],'검증 실패')
    text=verification_next_action(state)
    assert '진단 로그(.jsonl)' in text
    assert ('/retry-input ' in text)==pending
    assert '재처리 가능한 요청이 등록되지 않았어요' in text if not pending else '/pending-inputs' in text
    message,status=result_message(r.template,ProjectState(),TurnResult(state=state,saved=1,review_blocked=True))
    assert status=='failed' and text in message
    details=blocker_details(r.template,state)
    assert next(d for d in details if d['code']=='verification_failed')['next_action']==text


def test_explicit_technology_placement_shared_by_initial_and_review_prompts():
    from core.requirement_semantics import RULE_PLACEMENT_POLICY
    from core.object_contract import EXTRACT_PROMPT
    from extraction.semantic_reviewer import REVIEW_PROMPTS
    assert 'release_scope.tech_stack' in RULE_PLACEMENT_POLICY
    assert RULE_PLACEMENT_POLICY in EXTRACT_PROMPT
    assert RULE_PLACEMENT_POLICY in REVIEW_PROMPTS['combined']
    assert '유보한 영역은 확정 기술로 채우지 않는다' in RULE_PLACEMENT_POLICY
