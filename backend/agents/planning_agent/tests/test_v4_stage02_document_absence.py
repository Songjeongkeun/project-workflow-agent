# 문서에 명시된 부재와 실제 오류 기록 및 잘못된 통과 차단을 검사한다.
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import (Cell, CoverageTarget, LABELS, ProjectState, Question,
                                  Row, SYSTEM_OWNED_PATHS, Target, Template)
from core.semantic_transport import compact_semantic_payload, expand_semantic_payload
from extraction.semantic_absence import (ABSENCE_GUIDANCE, verified_document_absences,
                                        reconcile_document_absences)
from extraction.semantic_references import actual_location, candidate_aliases
from extraction.semantic_reviewer import (COVERAGE_READ_PROMPT, REVIEW_PROMPTS, REVIEW_PROMPT,
                                          SemanticReviewer, coverage_errors, coverage_ledger)
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import (AccuracyVerdict, MissingCheck, AuditedCoverage, AuditedFact, CoverageVerdict,
    SemanticIssue, SemanticTarget, StructuredDraft, StructuredField, StructuredVerdict,
    hold_issue, issue_id)
from extraction.structured_initial import ingest_initial
from tests.test_v4_stage01_assessment_locations import (RecordedInitial, UnrecordedRequest,
    recording_with_stage03_policy_restored)

ROOT = Path(__file__).resolve().parents[1]
DESIGN = 'user_experience.design_links'
REFERENCE = 'release_plan.glossary_and_references.url'
SOURCE = 'data_rules.fields.source'


def form(*, design='없음', reference='별도 참고 링크 없음.', policy='외부 사용자 접근을 허용하지 않는다.'):
    text = (ROOT/'templates/planning_initial_input.txt').read_text(encoding='utf-8-sig').strip()
    # This test uses the official form with another domain, not the facility fixture.
    return (text.replace('프로젝트명: ', '프로젝트명: 교육 신청 관리', 1)
            .replace('이용 조건 및 권한: ', '이용 조건 및 권한: '+policy, 1)
            .replace('디자인 링크: ', '디자인 링크: '+design, 1)
            .replace('참고 링크:', '참고 링크: '+reference, 1))


@pytest.fixture
def template():
    return Template(ROOT/'templates/planning-template.json')


def proofs_for(text, template, state=None, segments=None):
    return verified_document_absences(text, review_segments(text) if segments is None else segments,
                                      template, state if state is not None else ProjectState())


@pytest.mark.parametrize('path', [DESIGN, REFERENCE])
@pytest.mark.parametrize('value', ['없음', '해당 없음', 'none', 'N/A', '없다', '별도의 {label}가 없다.', '별도 {label} 없음.'])
def test_explicit_document_only_absence_is_source_proven_not_a_read_cell(template, path, value):
    label = LABELS[path]
    text = form(**{('design' if path == DESIGN else 'reference'): value.format(label=label)})
    state = ProjectState()
    before = state.model_copy(deep=True)
    proof = next(p for p in proofs_for(text, template, state).values() if p['path'] == path)
    assert proof['quote'] == review_segments(text)[proof['source_ref']]
    assert proof['label'] == label
    assert state == before
    assert not actual_location(CoverageTarget(path=path, item=None), template, state, {})


@pytest.mark.parametrize('value', ['', '미정', '추후 결정', '아직 없음', '없으면 별도로 승인한다',
    '없어야 한다', '없음, 출시 시 등록한다', '없음(추후 추가)', 'https://example.org/guide', '없음?'])
def test_blank_pending_conditional_positive_or_question_is_not_certified(template, value):
    text = form(design=value, reference=value)
    assert not proofs_for(text, template)


@pytest.mark.parametrize('fault', ['non_form', 'partial', 'wrong_title', 'wrong_segment', 'missing_section',
                                    'indented_fake', 'repeat_nonempty'])
def test_uncertain_structure_never_creates_absence_proof(template, fault):
    text = form()
    segments = None
    if fault == 'non_form': text = '디자인 링크: 없음.\n참고 링크: 없음.'
    elif fault == 'partial': text = text[text.index('[04 사용자 흐름 및 화면 구성]'):]
    elif fault == 'wrong_title': text = text.replace('요구사항 명세서','다른 문서',1)
    elif fault == 'wrong_segment': segments = list(reversed(review_segments(text)))
    elif fault == 'missing_section': text = text.replace('[개요]','',1)
    elif fault == 'indented_fake':
        text = form(design='',reference='').replace('요약: ', '요약:\n  디자인 링크: 없음.\n  참고 링크: 없음.',1)
    elif fault == 'repeat_nonempty':
        text = form(design='', reference='없음.\n\n용어: 예시\n정의: 문서\n참고 링크: https://example.org/guide')
    assert not proofs_for(text, template, segments=segments)


def test_same_line_following_requirement_and_business_absence_remain_separate(template):
    text = form(reference='없음. 출시 전 안내 문서를 제공한다.',
                policy='외부 사용자는 접근할 수 없다. 권한 정보는 미정이다.')
    segments = review_segments(text)
    proofs = proofs_for(text, template)
    assert any(p['quote'] == '참고 링크: 없음.' for p in proofs.values())
    for required in ['출시 전 안내 문서를 제공한다.', '권한 정보는 미정이다.',
                     '이용 조건 및 권한: 외부 사용자는 접근할 수 없다.']:
        assert segments.index(required) not in proofs


@pytest.mark.parametrize('fault', ['actual_design','actual_reference','disputed_design','disputed_reference'])
def test_candidate_nonempty_or_disputed_slot_is_not_proven(template, fault):
    state = ProjectState()
    path = DESIGN if fault.endswith('design') else REFERENCE
    item = 'R0001' if path == REFERENCE else None
    if item:
        state.rows[item] = Row(path='release_plan.glossary_and_references',label='용어')
    if fault.startswith('actual'):
        state.cells[Target(path=path,item=item).key()] = Cell(
            value=['https://example.org/design'] if path == DESIGN else 'https://example.org/ref',evidence=[])
    else:
        state.questions.append(Question(id='Q0001',kind='conflict',target=Target(path=path,item=item)))
    assert path not in {p['path'] for p in proofs_for(form(),template,state).values()}


@pytest.fixture
def reconciliation_case(template):
    text = form()
    proofs = proofs_for(text,template)
    proof = next(p for p in proofs.values() if p['path']==REFERENCE)
    ref = proof['source_ref']
    missing = SemanticIssue(kind='missing',description='별도 참고 링크는 없다.',source_indices=[ref],targets=[])
    genuine = SemanticIssue(kind='missing',description='외부 접근 차단이 누락됐다.',
        source_indices=[next(i for i,s in enumerate(review_segments(text)) if s.startswith('이용 조건 및 권한:'))],
        targets=[SemanticTarget(path='policies.eligibility_and_permissions',action='upsert')])
    verdict = StructuredVerdict(valid=False,issues=[missing,genuine])
    ledger = [{'fact_id':f'S{ref:04d}-F01','source_ref':ref,'description':missing.description,
        'disposition':'unresolved','targets':[],'issue_ids':[issue_id(missing)]},
        {'fact_id':'real','source_ref':genuine.source_indices[0],'description':genuine.description,
         'disposition':'unresolved','targets':[],'issue_ids':[issue_id(genuine)]}]
    return SimpleNamespace(text=text,proofs=proofs,proof=proof,ref=ref,missing=missing,genuine=genuine,
                           verdict=verdict,ledger=ledger)


def test_only_proven_nonrequirement_is_retired_and_original_verdict_unchanged(reconciliation_case):
    c = reconciliation_case
    before, old_ledger = c.verdict.model_copy(deep=True), deepcopy(c.ledger)
    result, ledger, records = reconcile_document_absences(c.verdict,c.ledger,c.proofs)
    assert result.issues == [c.genuine] and not result.valid
    assert ledger[0]['disposition']=='not_requirement' and ledger[0]['description']==c.proof['quote']
    assert ledger[0]['issue_ids']==[] and ledger[0]['targets']==[] and ledger[1]==old_ledger[1]
    assert records == [dict(c.proof, issue_ids=[issue_id(c.missing)])]
    assert c.verdict==before and c.ledger==old_ledger
    # The same source-only finding, if repeated in recheck, can be recognized
    # again without granting a write target or treating null as evidence.
    repeated=SemanticIssue(kind='missing',description='참고 링크 부재가 명시되지 않았다.',source_indices=[c.ref])
    result2,ledger2,records2=reconcile_document_absences(StructuredVerdict(valid=False,issues=[repeated]),ledger,c.proofs)
    assert result2.valid and not result2.issues and records2 and ledger2==ledger


@pytest.mark.parametrize('fault', ['no_proof','wrong_ref','unrelated_description','mixed_refs','targeted','held',
    'classification','regression','completion','uncertain_ledger','multiple_facts','wrong_receipt','represented',
    'mixed_issue','duplicate_metadata_issue','compound_ledger','invalid_verdict','missing_ledger'])
def test_unproven_or_mixed_issue_is_never_dismissed(reconciliation_case,fault):
    c=reconciliation_case
    verdict=c.verdict.model_copy(deep=True); ledger=deepcopy(c.ledger); proofs=deepcopy(c.proofs)
    issue=verdict.issues[0]
    if fault=='no_proof': proofs={}
    elif fault=='wrong_ref': issue.source_indices=[999]
    elif fault=='unrelated_description': issue.description='인증 정보원은 아직 없다.'
    elif fault=='mixed_refs': issue.source_indices.append(c.genuine.source_indices[0])
    elif fault=='targeted': issue.targets=[SemanticTarget(path=SOURCE,local_key='user',action='upsert')]
    elif fault=='held':
        issue.targets=[SemanticTarget(path=SOURCE,local_key='user',action='upsert')]
        verdict.issues[0]=hold_issue(issue,'독립 근거 부족')
    elif fault=='classification': issue.kind='classification'
    elif fault=='regression': issue.kind='regression'
    elif fault=='completion': issue._completion_gap=True
    elif fault=='uncertain_ledger': ledger[0]['disposition']='undecided'
    elif fault=='multiple_facts': ledger.insert(1,dict(ledger[0],fact_id='second'))
    elif fault=='wrong_receipt': ledger[0]['issue_ids']=['SI-invalid']
    elif fault=='represented': ledger[0].update(disposition='represented',targets=[{'path':REFERENCE,'item':'R0001'}])
    elif fault=='mixed_issue':
        verdict.issues.append(SemanticIssue(kind='missing',description='필수 데이터 출처 미정',source_indices=[c.ref]))
    elif fault=='duplicate_metadata_issue':
        verdict.issues.append(SemanticIssue(kind='missing',description='참고 링크 부재와 추가 확인이 필요하다.',source_indices=[c.ref]))
    elif fault=='compound_ledger': ledger[0]['description']+=' 계정 출처 확인도 필요하다.'
    elif fault=='invalid_verdict': verdict.valid=True
    elif fault=='missing_ledger': ledger.pop(0)
    # For faults changing the issue identity, keep the linked receipt accurate;
    # the intended semantic/authority guard, not a stale ID, must reject them.
    if fault in {'wrong_ref','unrelated_description','mixed_refs','targeted','held','classification','regression','completion'}:
        ledger[0]['issue_ids']=[issue_id(verdict.issues[0])]
    result, rows, records=reconcile_document_absences(verdict,ledger,proofs)
    assert result is verdict and rows is ledger and not records


def test_null_value_never_becomes_source_evidence(template):
    text = form(); state=ProjectState()
    state.rows['R0001']=Row(path='data_rules.fields',label='사용자 ID')
    state.cells[SOURCE+'@R0001']=Cell(value=None,evidence=[])
    assert not actual_location(CoverageTarget(path=SOURCE,item='R0001'),template,state,{})
    state.rows['R0002']=Row(path='release_plan.glossary_and_references',label='용어')
    state.cells[REFERENCE+'@R0002']=Cell(value=None,evidence=[])
    assert not actual_location(CoverageTarget(path=REFERENCE,item='R0002'),template,state,{})
    proof = next(p for p in proofs_for(text,template,state).values() if p['path']==REFERENCE)
    assert proof['quote']=='참고 링크: 별도 참고 링크 없음.'


def test_shared_prompt_and_transport_do_not_change_wire_schema(reconciliation_case):
    c=reconciliation_case
    assert all(ABSENCE_GUIDANCE in prompt for prompt in [COVERAGE_READ_PROMPT,REVIEW_PROMPT,*REVIEW_PROMPTS.values()])
    payload={'candidate_json':{'value':'long'*3000},'current_draft':[{'value':'long'*3000}],
             'source_text':c.text,'source_document_absences':list(c.proofs.values()),'review_phase':'accuracy'}
    wire=compact_semantic_payload(payload,'AccuracyVerdict',review=True)
    assert expand_semantic_payload(wire)==payload
    assert 'source_document_absences' not in StructuredVerdict.model_json_schema()['properties']


def _replay_context(recording, kind, template):
    rec=recording['recordings'][kind]
    base=ProjectState(initial_input_status='accepted',initial_document_id='DOC-000001',
        initial_document_digest=recording['source_raw_sha256'],initial_template_version='1.0',
        initial_registered_at=rec['registered_at'],initial_analysis_status='pending')
    fields={p:{'type':k,'label':LABELS[p]} for p,k in template.fields.items() if p not in SYSTEM_OWNED_PATHS}
    return rec,base,fields


def test_recorded_failure_replay_retires_only_metadata_and_reaches_real_final_review_boundary(template):
    recording=json.loads((ROOT/'tests/fixtures/v4_stage01_initial_replay.json').read_text(encoding='utf8'))
    _,base,fields=_replay_context(recording,'failure',template)
    rec = recording_with_stage03_policy_restored(recording)
    before=base.model_copy(deep=True)
    class AdaptedRecheck(RecordedInitial):
        # The original recording cannot supply a reply to a changed request.
        # Adapt only the receipt of the now-retired, proven metadata issue.
        # All new findings and the actual correction/change receipts stay raw.
        def pop(self, phase, payload, schema):
            if phase=='recheck' and self.pending and self.pending[0]['phase']=='recheck':
                expected={i['issue_id'] for i in payload['previous_issues']}
                reply=self.pending[0]['response']
                extra=[c for c in reply['issue_checks'] if c['issue_id'] not in expected]
                original_issues=rec['replies'][0]['response']['issues']
                certified={p['source_ref'] for p in payload['source_document_absences']}
                allowed={issue_id(SemanticIssue.model_validate(i)) for i in original_issues
                         if len(i['source_indices'])==1 and i['source_indices'][0] in certified and not i['targets']}
                assert len(extra)==1 and {c['issue_id'] for c in extra}==allowed
                reply['issue_checks']=[c for c in reply['issue_checks'] if c['issue_id'] in expected]
            return super().pop(phase,payload,schema)
    model=AdaptedRecheck(rec);events=[];budget=RecoveryBudget()
    with pytest.raises(UnrecordedRequest,match='^coverage$'):
        ingest_initial(SimpleNamespace(template=template,fields=fields,model=model),base,
            recording['source_text'],recording['source_name'],budget=budget,trace=lambda e,d:events.append((e,d)))
    assert not model.pending and base==before and budget.remaining==4
    assert model.calls==['extract_core','extract_dependent']+[r['phase'] for r in rec['replies']]+['coverage']
    final=model.requests[-1]
    assert final['verification_kind']=='final' and final['candidate_json']==rec['expected']['json']
    assert len(final['previous_issues'])==2  # both genuine facility-registration findings preserved
    assert all(i['source_indices']==[177] for i in final['previous_issues'])
    retired=[d for e,d in events if e=='structured_document_absence_findings_resolved']
    assert len(retired)==2 and all(len(r['proofs'])==1 and r['proofs'][0]['source_ref']==273 for r in retired)
    assert not any(e=='structured_semantic_adjudication_failed' for e,d in events)
    assert [d['stage'] for e,d in events if e=='model_stage_failure']==['structured_review_coverage']
    # No actual final provider reply was recorded; never claim initial success.


@pytest.mark.parametrize('missing_business_policy', [False, True])
def test_actual_reviewer_does_not_confuse_document_absence_with_business_constraint(template, missing_business_policy):
    # A short, independently constructed domain uses the actual reviewer,
    # structural validation and actual source coverage. Only model output is mocked.
    text = form(design='', reference='없음.')
    segments=review_segments(text)
    project_ref=next(i for i,s in enumerate(segments) if s.startswith('프로젝트명:'))
    policy_ref=next(i for i,s in enumerate(segments) if s.startswith('이용 조건 및 권한:'))
    doc_ref=next(i for i,s in enumerate(segments) if s.startswith('참고 링크:'))
    draft=StructuredDraft(fields=[StructuredField(path='overview.project_name',value='교육 신청 관리',quotes=[segments[project_ref]])])
    if not missing_business_policy:
        draft.fields.append(StructuredField(path='policies.eligibility_and_permissions',
            value='외부 사용자 접근을 허용하지 않는다.',quotes=[segments[policy_ref]]))
    candidate,report=inspect_candidate(template,ProjectState(),draft,Source(text),0,len(text))
    assert not report.issues
    before=candidate.state.model_copy(deep=True)
    missing=SemanticIssue(kind='missing',description='참고 링크가 없다.',source_indices=[doc_ref])
    issues=[missing]
    if missing_business_policy:
        # Even a targetless negative requirement must remain blocking.
        issues.append(SemanticIssue(kind='missing',description='외부 접근 금지 정책 누락',source_indices=[policy_ref]))
    rows=[]
    for idx,segment in enumerate(segments):
        disposition,targets,refs='not_requirement',[],[]
        description=segment
        if idx==doc_ref:
            disposition,refs='unresolved',[0]
            description=missing.description
        elif idx==policy_ref:
            if missing_business_policy:
                disposition,refs='unresolved',[1]
                description=issues[1].description
            else:
                disposition,targets='represented',[CoverageTarget(path='policies.eligibility_and_permissions')]
        elif idx==project_ref:
            disposition,targets='represented',[CoverageTarget(path='overview.project_name')]
        rows.append(AuditedCoverage(source_ref=idx,facts=[AuditedFact(description=description,
            disposition=disposition,targets=targets,reason='원문 대조',issue_indices=refs)]))
    response=CoverageVerdict(valid=False,issues=issues,coverage=rows)
    assert not coverage_errors(response,text,template,report.normalized,candidate.state)
    calls=[]
    class Mock:
        supports_scoped_semantic_review=True
        def structured_review(self,payload):
            calls.append(payload)
            if payload['review_phase']=='coverage':
                return response.model_copy(deep=True)
            assert payload['review_phase']=='accuracy'
            assert {i['issue_id'] for i in payload['missing_issues']}=={issue_id(i) for i in issues}
            return AccuracyVerdict(valid=True,issues=[],missing_checks=[MissingCheck(issue_id=issue_id(i),
                status='confirmed',locations=[],reason='원문과 후보 대조') for i in issues])
    fields={p:{'type':kind,'label':LABELS[p]} for p,kind in template.fields.items() if p not in SYSTEM_OWNED_PATHS}
    reviewer=SemanticReviewer(Mock(),template,fields,text,0,{'previous_context':'','identities':{},'existing':{}},RecoveryBudget(),None)
    verdict=reviewer.review(candidate,report.normalized)
    assert [p['review_phase'] for p in calls]==['coverage','accuracy']
    assert [p['source_ref'] for p in calls[0]['source_document_absences']]==[doc_ref]
    assert verdict.valid is (not missing_business_policy)
    assert verdict.issues==issues[1:]
    ledger=next(row for row in reviewer.ledger if row['source_ref']==doc_ref)
    assert ledger['disposition']=='not_requirement' and ledger['description']==segments[doc_ref]
    assert not ledger['targets'] and not ledger['issue_ids']
    assert candidate.state==before
