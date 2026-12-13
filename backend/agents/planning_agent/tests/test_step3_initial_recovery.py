# 실제 실패 응답과 이후 모의 응답을 구분해 최초 분석의 교정·저장 보호를 검사한다.
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.model_runtime import RecoveryBudget, ModelError
from core.planning_logic import Source, review_segments
from core.planning_schema import CoverageTarget, LABELS, ProjectState, SYSTEM_OWNED_PATHS, Template
from extraction.semantic_correction import preserve_missing_values
from extraction.semantic_policy_coverage import (
    INCOMPLETE_POLICY_REASON, policy_source_units, retain_incomplete_policy_units,
)
from extraction.semantic_reviewer import SemanticReviewer, coverage_errors
from extraction.structured_contracts import (
    AccuracyVerdict, AuditedFact, FieldAudit, MissingCheck, SemanticIssue,
    SemanticTarget, StructuredDraft, StructuredField, StructuredPatch,
    StructuredVerdict, issue_id,
)
from extraction.structured_initial import ingest_initial
from tests.test_stage3_semantic_review import recheck_response
from tests.test_v4_stage01_assessment_locations import RecordedInitial, UnrecordedRequest
from tests.test_v4_stage03_policy_coverage import BODY, make_case, coverage

ROOT = Path(__file__).resolve().parents[1]
SOURCE_PATH = 'data_rules.fields.source'
POLICY = 'policies.eligibility_and_permissions'


@pytest.fixture(scope='module')
def template():
    return Template(ROOT / 'templates/planning-template.json')


@pytest.fixture(scope='module')
def records():
    raw = json.loads((ROOT/'tests/fixtures/step3_initial_hotfix_replay.json').read_text(encoding='utf8'))
    original = json.loads((ROOT/'tests/fixtures/v4_stage01_initial_replay.json').read_text(encoding='utf8'))
    assert sha256(original['source_text'].encode()).hexdigest() == raw['source_sha256']
    return raw, original


def run_recording(template, records, kind, model_class=RecordedInitial):
    raw, original = records
    rec = raw[kind]
    model = model_class(rec)
    base = ProjectState(initial_input_status='accepted', initial_document_id='DOC-000001',
        initial_document_digest=raw['source_sha256'], initial_template_version='1.0',
        initial_registered_at=rec['registered_at'], initial_analysis_status='pending')
    snapshot = base.model_copy(deep=True)
    events = []
    fields = {p: {'type':k, 'label':LABELS[p]} for p,k in template.fields.items()
              if p not in SYSTEM_OWNED_PATHS}
    def run():
        try:
            return ingest_initial(SimpleNamespace(model=model, template=template, fields=fields),
                base, original['source_text'], original['source_name'], budget=RecoveryBudget(),
                trace=lambda e,d:events.append((e,d)))
        finally:
            assert base == snapshot
    return model, events, run


def test_actual_coverage_failure_reaches_independent_accuracy(template, records):
    model, events, run = run_recording(template, records, 'coverage')
    with pytest.raises(UnrecordedRequest, match='^accuracy$'):
        run()
    assert model.calls == ['extract_core','extract_dependent','coverage','coverage','accuracy']
    # The real trace contains no accuracy response; do not claim final success.
    assert model.pending[0]['phase'] == 'coverage'
    req = model.requests[-1]
    assert len(req['missing_issues']) == 1
    missing = req['missing_issues'][0]
    assert missing['source_indices'] == [176]
    assert missing['targets'] == [{'path':'policies.behavior_and_state_changes','local_key':None,'action':'upsert'}]
    source = review_segments(records[1]['source_text'])[176].partition(':')[2].strip()
    assert source in missing['description']
    facts = [f for f in req['coverage_ledger'] if f['source_ref']==176]
    assert facts[0]['disposition'] == 'unresolved' and facts[0]['description'] == source
    assert facts[0]['issue_ids'] == [missing['issue_id']]
    assert any(e == 'structured_semantic_incomplete_policy_retained' and d['source_refs']==[176]
               for e,d in events)
    assert not any(e=='structured_initial_accepted' for e,d in events)


def test_actual_rejected_source_restatement_reaches_independent_recheck(template, records):
    model, events, run = run_recording(template, records, 'restatement')
    with pytest.raises(UnrecordedRequest, match='^recheck$'):
        run()
    assert model.calls == ['extract_core','extract_dependent','coverage','coverage','accuracy',
                           'adjudicate','correct','recheck','correct','recheck']
    assert not model.pending
    req = model.requests[-1]
    assert len(req['previous_changes']) == 1
    change = req['previous_changes'][0]
    assert change['path'] == SOURCE_PATH and change['local_key']=='시설 코드'
    assert change['after']['value']=='시설운영팀이 사전에 등록한 시설 목록에서 직원이 선택'
    assert set(change['before']['quotes']) < set(change['after']['quotes'])
    assert req['candidate_json']['data_rules']['fields'][1]['source'] == change['after']['value']
    rejects = [d['reason'] for e,d in events if e=='structured_semantic_patch_rejected']
    assert rejects == ['new_changed_field_error']
    assert not any(e=='structured_initial_accepted' for e,d in events)


def test_source_candidate_is_still_rejected_on_independent_regression(template, records):
    class RejectSecondRestatement(RecordedInitial):
        def pop(self, phase, payload, schema):
            if phase=='recheck' and not self.pending:
                # This new reply is deliberately synthetic. The recorded trace
                # stopped before the second independent recheck.
                self.calls.append(phase);self.requests.append(deepcopy(payload))
                if self.calls.count('recheck') > 2:
                    raise UnrecordedRequest(phase)
                change = payload['previous_changes'][0]
                assert change['after']['value']=='시설운영팀이 사전에 등록한 시설 목록에서 직원이 선택'
                bad = SemanticIssue(kind='regression',description='모의 독립 검토: 기존 제한 손실',
                    source_indices=[177],targets=[SemanticTarget(path=SOURCE_PATH,local_key='시설 코드',action='upsert')])
                return recheck_response(payload, statuses={i['issue_id']:'unresolved' for i in payload['previous_issues']},
                    issues=[bad],bad=[(SOURCE_PATH,'시설 코드')])
            return super().pop(phase,payload,schema)
    model, events, run = run_recording(template,records,'restatement',RejectSecondRestatement)
    # A second rejected candidate must not be committed. The next correction
    # reply does not exist in the recorded trace.
    with pytest.raises(UnrecordedRequest, match='^correct$'):
        run()
    assert any(e=='structured_semantic_patch_rejected' and d['reason']=='regression' for e,d in events)
    assert not any(e=='structured_initial_semantic_patch' for e,d in events)


def source_case(template, old_value='직원이 사전 등록 시설 목록에서 선택', new_value='시설운영팀이 사전에 등록한 시설 목록에서 직원이 선택',
                *, path=SOURCE_PATH, old_mode='set', new_mode='set', old_citation=True, new_citation=True):
    old = StructuredField(path=path,local_key='시설 코드',value=old_value,mode=old_mode,quotes=['기존 원문'])
    new = StructuredField(path=path,local_key='시설 코드',value=new_value,mode=new_mode,
        quotes=(['기존 원문'] if old_citation else [])+(['추가 원문'] if new_citation else []))
    d=StructuredDraft(fields=[old]); p=StructuredPatch(upsert=[new])
    v=StructuredVerdict(valid=False,issues=[SemanticIssue(kind='missing',description='출처 보완',source_indices=[1],
        targets=[SemanticTarget(path=path,local_key='시설 코드',action='upsert')])])
    return d,p,v


def test_source_restatement_opt_in_preserves_both_citations(template):
    d,p,v=source_case(template); before=deepcopy((d,p,v))
    result=preserve_missing_values(d,p,v,template,2,allow_reviewed_source_restatement=True)
    assert result.upsert[0].value==p.upsert[0].value
    assert result.upsert[0].quotes==['기존 원문','추가 원문']
    assert (d,p,v)==before
    assert preserve_missing_values(d,p,v,template,2).upsert[0].value==d.fields[0].value+'\n'+p.upsert[0].value


@pytest.mark.parametrize('kwargs',[
    {'old_citation':False}, {'new_citation':False}, {'old_mode':'append'}, {'new_mode':'append'},
    {'old_value':'직원이 사전 등록 시설 목록에서 선택. 관리자 승인 후 사용한다.'},
    {'old_value':'직원이 사전 등록 시설 목록에서 최대 3건 선택'},
    {'old_value':'관리자만 사전 등록 시설 목록에서 선택'},
    {'new_value':'시설운영팀이 사전에 등록한 시설 목록'},
    {'path':'data_rules.fields.purpose'},
])
def test_protected_merge_unchanged_for_nonrestatements(template, kwargs):
    d,p,v=source_case(template,**kwargs)
    assert preserve_missing_values(d,p,v,template,2,allow_reviewed_source_restatement=True)==preserve_missing_values(d,p,v,template,2)


def split_case(template):
    c=make_case(template,policy_value='관리자는 승인 자료 열람 가능.',policy_quote='관리자는 승인된 자료를 열람할 수')
    issue=SemanticIssue(kind='missing',description='외부 사용자 열람 차단 누락',source_indices=[c.ref],
        targets=[SemanticTarget(path=POLICY,action='upsert')])
    v=coverage(c,description=issue.description,disposition='unresolved',issue=issue)
    v.coverage[c.ref].facts.insert(0,AuditedFact(description='관리자는 승인 자료를 열람할 수 있다.',
        disposition='represented',targets=[CoverageTarget(path=POLICY)],reason='일부 정책 반영',issue_indices=[]))
    c.units=policy_source_units(c.text,c.segments)
    return c,v


def normalized(c,v):
    return retain_incomplete_policy_units(v,c.segments,c.units,c.template,c.draft,c.state)


def errors(c,v):
    return coverage_errors(v,c.text,c.template,c.draft,c.state,coverage_only=True)


def test_mixed_unanchored_policy_stays_unresolved_without_more_permissions(template):
    c,v=split_case(template);before=v.model_copy(deep=True);state=c.state.model_copy(deep=True)
    assert errors(c,v)==[f'coverage_unanchored_policy_fact:source_ref={c.ref}:fact=1']
    repaired=normalized(c,v)
    assert not errors(c,repaired) and not repaired.valid
    assert repaired.issues[0].targets==before.issues[0].targets
    assert repaired.issues[0].source_indices==before.issues[0].source_indices
    assert repaired.coverage[c.ref].facts[0].disposition=='unresolved'
    assert repaired.coverage[c.ref].facts[0].reason==INCOMPLETE_POLICY_REASON
    assert repaired.coverage[c.ref].facts[0].description==BODY
    assert v==before and c.state==state and normalized(c,repaired) is repaired


@pytest.mark.parametrize('fault',['invalid_location','wrong_source','wrong_target','bad_issue_index','no_missing_issue',
                                  'mixed_nonrequirement','unvalidated_source','valid_flag','duplicate_entry'])
def test_mixed_policy_recovery_does_not_mask_other_contract_errors(template,fault):
    c,v=split_case(template);f=v.coverage[c.ref].facts
    if fault=='invalid_location':f[0].targets=[CoverageTarget(path='not.a.field')]
    elif fault=='wrong_source':v.issues[0].source_indices=[c.other]
    elif fault=='wrong_target':v.issues[0].targets=[SemanticTarget(path='overview.summary',action='upsert')]
    elif fault=='bad_issue_index':f[1].issue_indices=[99]
    elif fault=='no_missing_issue':v.issues=[];v.valid=True;f.pop()
    elif fault=='mixed_nonrequirement':f.append(AuditedFact(description='별도',disposition='not_requirement',reason='설명',targets=[],issue_indices=[]))
    elif fault=='unvalidated_source':c.units={}
    elif fault=='valid_flag':v.valid=True
    elif fault=='duplicate_entry':v.coverage.append(v.coverage[c.ref].model_copy(deep=True))
    result=normalized(c,v)
    if fault=='duplicate_entry':
        assert errors(c,result)  # duplicate source index still fails closed
    else:
        assert result is v and errors(c,result)


def test_anchored_partial_policy_keeps_original_receipts(template):
    c,v=split_case(template)
    c.state.cells[POLICY].evidence[0].quote=c.segments[c.ref]
    assert normalized(c,v) is v and not errors(c,v)


def test_accuracy_cannot_discharge_incomplete_policy_on_unverified_positive(template, monkeypatch):
    c,v=split_case(template);calls=[]
    monkeypatch.setattr('extraction.semantic_reviewer.review_phases',lambda _:('coverage','accuracy'))
    class Model:
        supports_scoped_semantic_review=True
        supports_field_semantic_audit=True
        def structured_review(self,payload):
            calls.append(payload)
            if payload['review_phase']=='coverage':return v.model_copy(deep=True)
            assert payload['review_phase']=='accuracy'
            assert len(payload['missing_issues'])==1
            return AccuracyVerdict(valid=True,issues=[],missing_checks=[MissingCheck(
                issue_id=payload['missing_issues'][0]['issue_id'],status='represented',
                locations=[CoverageTarget(path=POLICY)],reason='모의 잘못된 정상 판정')],
                field_audit=FieldAudit(supported=list(range(len(payload['current_draft']))),problems=[],uncertain=[]))
    fields={p:{'type':k,'label':LABELS[p]} for p,k in template.fields.items() if p not in SYSTEM_OWNED_PATHS}
    reviewer=SemanticReviewer(Model(),template,fields,c.text,0,{'previous_context':'','identities':{},'existing':{}},RecoveryBudget(),None)
    result=reviewer.full_review(c.candidate,c.draft)
    assert not result.valid and len(result.issues)==1 and not result.issues[0].targets
    assert [p['review_phase'] for p in calls]==['coverage','accuracy']
    # Final review must not use the provisional normalization at all.
    calls.clear()
    reviewer=SemanticReviewer(Model(),template,fields,c.text,0,{'previous_context':'','identities':{},'existing':{}},RecoveryBudget(),None)
    with pytest.raises(ModelError):reviewer.full_review(c.candidate,c.draft,final=True)
    assert calls and all(p['review_phase']=='coverage' for p in calls)


@pytest.mark.parametrize('kind',['coverage','restatement'])
def test_mock_followup_requires_final_review_and_only_commits_authorized_field(template, records, kind):
    # 실제 기록 이후는 모의 응답으로 교정 및 최종 검토와 허용 범위만 저장하는 동작을 검사한다.
    source=records[1]['source_text']; segments=review_segments(source)
    body=segments[176].partition(':')[2].strip()
    raw=records[0][kind]
    coverage_replies=[r['response'] for r in raw['replies'] if r['phase']=='coverage']
    class MockFollowup(RecordedInitial):
        def pop(self,phase,payload,schema):
            final=payload.get('verification_kind')=='final'
            if kind=='coverage' and phase=='accuracy' and self.pending and self.pending[0]['phase']=='coverage':
                # The earlier run stopped in coverage; do not consume the old
                # third coverage receipt as if it were the new accuracy reply.
                self.unused_recorded_replies=deepcopy(self.pending);self.pending=[]
            if self.pending:
                return super().pop(phase,payload,schema)
            self.calls.append(phase);self.requests.append(deepcopy(payload))
            if phase=='accuracy':
                checks=[MissingCheck(issue_id=i['issue_id'],status='confirmed',locations=[],reason='모의 독립 누락 확인')
                        for i in payload['missing_issues']]
                return AccuracyVerdict(valid=True,issues=[],missing_checks=checks,field_audit=FieldAudit(
                    supported=list(range(len(payload['current_draft']))),problems=[],uncertain=[]))
            if phase=='correct' and kind=='coverage':
                return StructuredPatch(upsert=[StructuredField(path='policies.behavior_and_state_changes',
                    value=body,quotes=[segments[176]])])
            if phase=='recheck':
                return recheck_response(payload)
            if phase=='coverage' and final:
                # Reuse the recorded normal receipts. Only replace the actual
                # repaired source receipt, and independently mock the final audit.
                rows={e['source_ref']:deepcopy(e) for e in coverage_replies[0]['coverage']}
                for e in coverage_replies[1]['coverage']:
                    if e['source_ref']==124:rows[124]=deepcopy(e)
                if kind=='coverage':
                    assert body in payload['candidate_json']['policies']['behavior_and_state_changes']
                    rows[176]['facts']=[dict(description=body,disposition='represented',
                        targets=[dict(path='policies.behavior_and_state_changes',item=None)],
                        reason='모의 최종 검토: 원문 전체가 실제 후보에 있음',issue_indices=[])]
                return schema.model_validate(dict(valid=True,issues=[],coverage=list(rows.values()),field_audit=None))
            raise UnrecordedRequest(phase)
    model,events,run=run_recording(template,records,kind,MockFollowup)
    result=run()
    assert result.source_review_verified and not result.review_blocked, result.reviews
    expected=deepcopy(next(p['candidate_json'] for p in model.requests
                           if p.get('review_phase')=='accuracy' and p.get('verification_kind')=='initial'))
    if kind=='coverage':
        expected['policies']['behavior_and_state_changes']+='\n'+body
    else:
        expected['data_rules']['fields'][1]['source']='시설운영팀이 사전에 등록한 시설 목록에서 직원이 선택'
    assert template.export(result.state)==expected
    assert [p['review_phase'] for p in model.requests if p.get('verification_kind')=='final']==['coverage','accuracy']
    assert any(e=='structured_initial_accepted' for e,d in events)
