# 공통 검증의 전송·오류 차단·파서 명시값·회귀 조건을 검사한다.
from pathlib import Path
from copy import deepcopy
from types import SimpleNamespace
import json

import pytest
from pydantic import ValidationError

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState, Template
from extraction.structured_candidate import apply_patch
from extraction.structured_contracts import StructuredDraft, StructuredField, StructuredPatch
from extraction.unified_validation import (REVIEW_PROMPT, ReviewFinding, ReviewTarget,
    UnifiedReviewResponse, validate_initial_candidate, _spans)
from providers.gpt.adapter import GPTExtractor
from providers.gpt.runtime import GPTRuntime, GPTSettings
from providers.gpt.schema_adapter import prepare_contract_schema
from storage.initial_parser import parse_initial_text

ROOT = Path(__file__).resolve().parents[1]
SUMMARY = 'overview.summary'
POLICY = 'policies.eligibility_and_permissions'
STORAGE = 'data_rules.storage_and_management'
TEXT = '사내 요청 관리 서비스다.\n직원만 이용한다.\n종료된 신청 정보는 90일 동안 보관한다.'


@pytest.fixture
def template():
    return Template(ROOT / 'templates/planning-template.json')


@pytest.fixture
def simple():
    return StructuredDraft(fields=[StructuredField(path=SUMMARY, value=review_segments(TEXT)[0], quotes=[review_segments(TEXT)[0]])])


def reply(payload, findings=(), **changes):
    # Scripted reviewer receipts for tests that are not about the receipt itself.
    # No production code derives a supported verdict from mere field presence.
    prev=payload.get('previous_review',{})
    fields=payload['candidate_fields']
    prior=[]
    changed={ (f['path'],f['local_key']) for f in prev.get('changed_targets',[]) }
    for i,old in enumerate(prev.get('previous_findings',[])):
        keys={(t['path'],t['local_key']) for t in old['targets']}
        unresolved=any(keys & {(t.path,t.local_key) for t in f.targets} or set(old['source_indices']) & set(f.source_indices) for f in findings)
        # Missing prior findings on untouched fields deliberately stay invalid.
        prior.append(dict(index=i,status='unresolved' if unresolved or not keys or not keys <= changed else 'resolved',
                          field_indices=[f['index'] for f in fields if (f['path'],f['local_key']) in keys],reason='모의 이전 오류 대조'))
    checks=[dict(index=c['index'],status='supported',reason='모의 변경값 원문 대조')
            for c in prev.get('previous_changes',[])]
    return UnifiedReviewResponse.model_validate(dict(reviewed_sources=[s['index'] for s in payload['source_segments']],
                                  reviewed_fields=[s['index'] for s in fields], findings=list(findings),prior_checks=prior,change_checks=checks)).model_copy(update=changes)


class Reviewer:
    def __init__(self, fn=reply):
        self.fn = fn
        self.calls = []

    def unified_review(self, payload):
        self.calls.append(deepcopy(payload))
        return self.fn(payload)

    def structured_review(self, *args):
        pytest.fail('legacy review must not be called')

    def completion_inventory(self, *args):
        pytest.fail('separate completion audit must not be called')


def target(path, key=None, action='upsert'):
    return ReviewTarget(path=path, local_key=key, action=action)


def finding(kind='missing', *, refs=(1,), reads=(), targets=None, description='누락된 조건'):
    return ReviewFinding(kind=kind, description=description, source_indices=list(refs), field_indices=list(reads),
                         targets=[target(POLICY)] if targets is None else targets)


def validate(template, simple, fn=reply, *, text=TEXT, parsed=None, budget=None):
    base = ProjectState()
    before = base.model_dump()
    snapshot = simple.model_dump()
    model = Reviewer(fn)
    result = validate_initial_candidate(model, template, base, simple, Source(text), parsed=parsed,
                                        budget=budget if budget is not None else RecoveryBudget(remaining=0))
    assert base.model_dump() == before
    assert simple.model_dump() == snapshot
    return result, model


@pytest.mark.parametrize('name', ['01-equipment-reservation.txt', '02-inspection-issue-tracker.txt',
    '03-archive-delivery-request.txt', '04-training-material-review.txt',
    '04_internal_facility_repair_verified.txt', '05-lost-property-report.txt', '05-office-supply-request-demo.txt'])
def test_form_examples_one_review_contract(name, template):
    text = (ROOT / 'examples' / name).read_text(encoding='utf-8-sig')
    parsed = parse_initial_text(text, template)
    r, model = validate(template, parsed.draft(), text=text, parsed=parsed)
    assert r.valid and len(model.calls) == 1 and not r.repairable_issues
    p = model.calls[0]
    assert p['source_text'] == text
    assert [x['text'] for x in p['source_segments']] == review_segments(text)
    assert len(p['parsed_slots']) == len(parsed.slots)
    assert len(p['candidate_fields']) == len(r.inspection.normalized.fields)
    assert 'coverage_ledger' not in p and 'review_phase' not in p
    for s, row in zip(parsed.slots, p['parsed_slots'], strict=True):
        assert s.raw == row['raw'] and s.status == row['status']
        assert all(0 <= i < len(p['source_segments']) for i in row['source_indices'])


@pytest.mark.parametrize('bad', [
    dict(path='unknown.path', value='직원만 이용한다.', quotes=['직원만 이용한다.']),
    dict(path=POLICY, value='허용', quotes=['원문에 없는 문장']),
    dict(path='release_scope.features.id', local_key='a', value='FEAT-1', quotes=['직원만 이용한다.']),
    dict(path='release_scope.features.name', local_key=None, value='이용', quotes=['직원만 이용한다.']),
    dict(path='release_scope.features.priority', local_key='a', value='P0', quotes=['직원만 이용한다.']),
])
def test_invalid_structure_stops_before_gpt(template, bad):
    r, m = validate(template, StructuredDraft(fields=[StructuredField(**bad)]))
    assert not r.valid and r.trial is None and r.inspection.problems
    assert not m.calls and not r.repairable_issues


def test_previous_failure_shape_multi_fact_repair_survives_uncertainty(template):
    # The real regression input; the response is a constructed one-contract equivalent,
    # not an actual new API response or a continuation of the old JSONL log.
    text = (ROOT / 'examples/04_internal_facility_repair_verified.txt').read_text(encoding='utf-8-sig')
    parsed = parse_initial_text(text, template)
    def review(p):
        src = next(s['index'] for s in p['source_segments'] if '한국 표준시' in s['text'])
        other = next(s['index'] for s in p['source_segments'] if '시설운영팀이 사전에 등록' in s['text'])
        screens = [f for f in p['candidate_fields'] if f['path'] == 'user_experience.screens.displayed_information' and '생성 시각' in f['value']]
        facility = next(f for f in p['candidate_fields'] if f['path'] == 'data_rules.fields.source' and '사전 등록 시설' in f['value'])
        return reply(p, [finding('uncertain', refs=[src], targets=[], description='UTC 저장 규칙의 반영 범위는 재검토 필요'),
            finding(refs=[src], reads=[f['index'] for f in screens], targets=[target(f['path'],f['local_key']) for f in screens], description='화면 한국 표준시 표시 누락'),
            finding(refs=[other], reads=[facility['index']], targets=[target(facility['path'],facility['local_key'])], description='시설운영팀 사전 등록 주체 누락')])
    r, m = validate(template, parsed.draft(), review, text=text, parsed=parsed)
    assert not r.valid and len(m.calls) == 1
    assert len(r.findings) == 3 and len(r.repairable_issues) == 2
    assert len(r.repairable_issues[0].targets) == 2
    assert r.repairable_issues[0].source_indices == [176]
    assert r.repairable_issues[1].source_indices == [177]
    assert r.findings[0].kind == 'uncertain' and not r.findings[0].targets


@pytest.mark.parametrize('changes', [dict(reviewed_sources=[0,1]), dict(reviewed_sources=[0,1,1]),
    dict(reviewed_sources=[0,1,2,999]), dict(reviewed_sources=[-1,0,1,2]),
    dict(reviewed_fields=[]), dict(reviewed_fields=[0,0]), dict(reviewed_fields=[0,999])])
def test_incomplete_receipt_blocks_pass_without_erasing_other_issue(template, simple, changes):
    r, m = validate(template, simple, lambda p: reply(p, [finding()], **changes))
    assert not r.valid and len(m.calls) == 1
    assert any(f.kind == 'uncertain' and not f.targets for f in r.findings)
    assert len(r.repairable_issues) == 1


@pytest.mark.parametrize('bad', [
    finding(refs=[-1]), finding(refs=[999]), finding(refs=[1,1]), finding(refs=[]),
    finding(reads=[999]), finding(reads=[0,0]), finding(description=' '),
    finding(targets=[target('unknown.path')]), finding(targets=[target('release_scope.features.id','new:x')]),
    finding(targets=[target(POLICY,'fake')]), finding(targets=[target('release_scope.features.name')]),
    finding(targets=[target('release_scope.features.name','fake')]),
    finding(targets=[target('release_scope.features','new:x')]),
    finding(targets=[target('release_scope.features.behavior_and_value','new:x')]),
    finding(targets=[target(POLICY,action='remove')]),
    finding(targets=[target(SUMMARY)]),
    finding(targets=[target(SUMMARY,action='remove')],reads=[0]),
    finding(targets=[target(POLICY),target(POLICY)]),
    finding('unsupported', refs=[], reads=[], targets=[target(SUMMARY,action='remove')]),
    finding('unsupported', refs=[], reads=[0], targets=[target(SUMMARY)]),
    finding('uncertain', targets=[target(POLICY)]),
])
def test_invalid_issue_has_no_write_permission_and_independent_issue_survives(template, simple, bad):
    other = finding(refs=[2],targets=[target(STORAGE)],description='보관 조건 누락')
    r, m = validate(template, simple, lambda p: reply(p,[bad,other]))
    assert len(m.calls) == 1 and not r.valid
    assert len(r.repairable_issues) == 1 and r.repairable_issues[0].description == other.description
    assert r.findings[0].kind == 'uncertain' and not r.findings[0].targets


def test_unreviewed_source_cannot_authorize_write(template, simple):
    r, _ = validate(template,simple,lambda p:reply(p,[finding()],reviewed_sources=[0,2]))
    assert not r.valid and not r.repairable_issues


def test_targetless_issue_is_not_pass_and_cannot_write(template, simple):
    r, _ = validate(template,simple,lambda p:reply(p,[finding(targets=[])]))
    assert not r.valid and not r.repairable_issues and r.findings[0].kind == 'missing'


def test_conflicting_operations_hold_only_affected_findings(template, simple):
    a = finding('unsupported',refs=[],reads=[0],targets=[target(SUMMARY,action='remove')])
    b = finding('distorted',reads=[0],targets=[target(SUMMARY)])
    c = finding(refs=[2],targets=[target(STORAGE)])
    r, _ = validate(template,simple,lambda p:reply(p,[a,b,c]))
    assert len(r.repairable_issues) == 1 and r.repairable_issues[0].targets[0].path == STORAGE
    assert all(not f.targets and f.kind == 'uncertain' for f in r.findings[:2])


def test_exact_new_row_scope_no_whole_row_expansion(template, simple):
    issue = finding(targets=[target('release_scope.features.name','new:request'),
                             target('release_scope.features.behavior_and_value','new:request')])
    r, _ = validate(template,simple,lambda p:reply(p,[issue]))
    assert not r.valid and len(r.repairable_issues) == 1
    assert len(r.repairable_issues[0].targets) == 2


def test_unsupported_removal_requires_current_read(template, simple):
    issue = finding('unsupported',refs=[],reads=[0],targets=[target(SUMMARY,action='remove')])
    r,_ = validate(template,simple,lambda p:reply(p,[issue]))
    assert len(r.repairable_issues) == 1 and r.repairable_issues[0].targets[0].action == 'remove'


def test_same_validator_used_after_correction(template, simple):
    r,_ = validate(template,simple,lambda p:reply(p,[finding()]))
    assert not r.valid and len(r.repairable_issues) == 1
    fixed = apply_patch(simple,StructuredPatch(upsert=[StructuredField(path=POLICY,value=review_segments(TEXT)[1],quotes=[review_segments(TEXT)[1]])]))
    r2,m = validate(template,fixed)
    assert r2.valid and len(m.calls)==1
    assert len(simple.fields)==1 and len(fixed.fields)==2


@pytest.mark.parametrize('error', [ModelError('API unavailable',kind='server_transient'), TimeoutError('timeout'), ConnectionError('offline')])
def test_provider_failure_remains_unverified_without_permission(template,simple,error):
    def fail(_): raise error
    r,m = validate(template,simple,fail)
    assert not r.valid and r.trial is not None and len(m.calls)==1
    assert r.findings[0].kind == 'uncertain' and not r.repairable_issues


def test_malformed_model_response_uses_existing_bounded_transport_retry(template,simple):
    calls=[]
    def respond(p):
        calls.append(p)
        return {} if len(calls)==1 else reply(p)
    budget=RecoveryBudget(remaining=1)
    r,m=validate(template,simple,respond,budget=budget)
    assert r.valid and len(m.calls)==2 and budget.remaining==0
    assert m.calls[1]['recovery_feedback']['kind']=='response_schema'


@pytest.mark.parametrize('value', [dict(reviewed_sources=[True],reviewed_fields=[],findings=[]),
    dict(reviewed_sources=[],reviewed_fields=[],findings=[],valid=True),
    dict(reviewed_sources=[],findings=[]),
    dict(reviewed_sources=[],reviewed_fields=[],findings=[dict(kind='unknown',description='x',source_indices=[],field_indices=[],targets=[])])])
def test_wire_schema_strict(value):
    with pytest.raises(ValidationError): UnifiedReviewResponse.model_validate(value)


def form_with_values(template):
    text=(ROOT/'examples/01-equipment-reservation.txt').read_text(encoding='utf-8-sig')
    return parse_initial_text(text,template)


@pytest.mark.parametrize('path', ['release_scope.features.included_in_release','release_scope.features.name',
    'release_scope.features.done_criteria','release_scope.features.priority','overview.written_on'])
def test_missing_explicit_parser_value_cannot_be_approved(template,path):
    parsed=form_with_values(template)
    draft=parsed.draft()
    original=next(f for f in draft.fields if f.path==path)
    if path=='release_scope.features.name':
        # Delete all row fields and its incoming explicit links to retain structural validity.
        draft.fields=[f for f in draft.fields if f.local_key!=original.local_key and original.local_key not in f.feature_keys]
    else:
        draft.fields.remove(original)
    r,m=validate(template,draft,text=parsed.source,parsed=parsed)
    assert not r.valid
    assert any(t.path==path for i in r.repairable_issues for t in i.targets) or r.inspection.problems


def test_explicit_bool_change_not_approved(template):
    parsed=form_with_values(template); draft=parsed.draft()
    f=next(f for f in draft.fields if f.path=='release_scope.features.included_in_release')
    f.value=not f.value
    r,_=validate(template,draft,text=parsed.source,parsed=parsed)
    assert not r.valid and any(t.path==f.path for i in r.repairable_issues for t in i.targets)


def test_model_cannot_remove_protected_literal(template):
    parsed=form_with_values(template); draft=parsed.draft()
    def review(p):
        f=next(f for f in p['candidate_fields'] if f['path']=='release_scope.features.done_criteria')
        return reply(p,[finding('unsupported',refs=[],reads=[f['index']],targets=[target(f['path'],f['local_key'],action='remove')])])
    r,_=validate(template,draft,review,text=parsed.source,parsed=parsed)
    assert not r.valid and not r.repairable_issues


@pytest.mark.parametrize('source,changed', [
    ('종료된 신청 정보는 90일 동안 보관한다.','종료된 신청 정보는 60일 동안 보관한다.'),
    ('직원은 시작 시각부터 취소할 수 없다.','직원은 시작 시각부터 취소할 수 있다.'),
])
def test_direct_numeric_and_negation_guard_reused(template,source,changed):
    draft=StructuredDraft(fields=[StructuredField(path=STORAGE,value=changed,quotes=[source])])
    r,_=validate(template,draft,text=source)
    assert not r.valid and r.repairable_issues[0].kind=='distorted'


def test_form_label_does_not_hide_numeric_mutation(template):
    form=(ROOT/'templates/planning_initial_input.txt').read_text(encoding='utf-8-sig')
    text=form.replace('저장 및 관리 규칙:', '저장 및 관리 규칙: 종료된 신청 정보는 90일 동안 보관한다.')
    parsed=parse_initial_text(text,template); draft=parsed.draft()
    field=next(f for f in draft.fields if f.path==STORAGE)
    field.value=field.value.replace('90','60')
    r,_=validate(template,draft,text=text,parsed=parsed)
    assert not r.valid and r.repairable_issues[0].kind=='distorted'
    ref=r.repairable_issues[0].source_indices[0]
    assert '90일' in review_segments(text)[ref]


def test_parser_identity_row_requires_matching_source(template):
    parsed=form_with_values(template); draft=parsed.draft()
    path='release_scope.tech_stack.choice'
    removed=next(f for f in draft.fields if f.path==path)
    draft.fields=[f for f in draft.fields if f.local_key!=removed.local_key]
    bad=finding(targets=[target(path,removed.local_key)],refs=[0])
    r,_=validate(template,draft,lambda p:reply(p,[bad]),text=parsed.source,parsed=parsed)
    assert not r.valid and r.findings[0].kind=='uncertain'
    assert any(i.source_indices != [0] and any(t.path==path for t in i.targets) for i in r.repairable_issues)


def test_parsed_source_mismatch_rejected(template,simple):
    parsed=form_with_values(template)
    with pytest.raises(ValueError,match='parsed source'):
        validate_initial_candidate(Reviewer(),template,ProjectState(),simple,Source(TEXT),parsed=parsed)


def test_source_window_and_repeated_exact_segments():
    text='  같은 문장.\r\n같은 문장.\n 마지막.'
    spans=_spans(text)
    assert [text[a:b] for a,b in spans]==review_segments(text)
    assert spans[0][1] < spans[1][0]


def test_gpt_native_contract_and_mocked_sdk_transport(template,simple):
    class Client:
        calls=[]
        def __init__(self): self.responses=self
        def create(self,**kwargs):
            self.calls.append(kwargs)
            body={'reviewed_sources':[0,1,2],'reviewed_fields':[0],'findings':[],'prior_checks':[],'change_checks':[]}
            return SimpleNamespace(status='completed',incomplete_details=None,model='gpt-6-luna',
                output=[SimpleNamespace(type='message',role='assistant',status='completed',content=[SimpleNamespace(type='output_text',text=json.dumps(body))])],
                usage=SimpleNamespace(input_tokens=100,output_tokens=50,total_tokens=150,input_tokens_details=None,output_tokens_details=None))
    client=Client()
    adapter=GPTExtractor(GPTSettings('gpt-6-luna'))
    adapter.__dict__['runtime']=GPTRuntime(GPTSettings('gpt-6-luna'),client=client)
    r=validate_initial_candidate(adapter,template,ProjectState(),simple,Source(TEXT),budget=RecoveryBudget(remaining=0))
    assert r.valid and len(client.calls)==1
    plan=prepare_contract_schema(UnifiedReviewResponse,'auto')
    assert plan.native is not None
    wire=client.calls[0]['text']['format']
    assert wire['type']=='json_schema' and wire['strict'] is True
    assert set(wire['schema']['properties'])=={'reviewed_sources','reviewed_fields','findings','prior_checks','change_checks'}
    assert REVIEW_PROMPT in client.calls[0]['input'][0]['content']
    assert 'coverage_ledger' not in client.calls[0]['input'][1]['content']
