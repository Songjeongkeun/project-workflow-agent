# 모든 모델 응답을 모의 데이터로 제공하여 공통 교정 흐름을 검사한다.
from copy import deepcopy
from types import SimpleNamespace
import json

import pytest
from pydantic import ValidationError

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState
from extraction.structured_contracts import StructuredDraft, StructuredField, StructuredPatch
from extraction.unified_correction import (UnifiedCorrectionResponse, review_and_correct_initial,
    CORRECTION_PROMPT, _quote_refs)
from extraction.unified_validation import _spans
from providers.gpt.adapter import GPTExtractor
from providers.gpt.runtime import GPTSettings, GPTRuntime
from providers.gpt.schema_adapter import prepare_contract_schema
from storage.initial_parser import parse_initial_text
from tests.test_unified_validation import (template, simple, reply, finding, target, ROOT,
                                          SUMMARY, POLICY, STORAGE, TEXT)


def field(path, value, quote, key=None, **extra):
    return StructuredField(path=path, local_key=key, value=value, quotes=[quote], **extra)


def patch(*fields, remove=()):
    return StructuredPatch.model_validate({'upsert':[f.model_dump(mode='json') for f in fields],
        'remove':[dict(path=p,local_key=k) for p,k in remove]})


def index_patch(fields, *, remove=()):
    # 테스트에서만 구형 인용문을 원문 번호 기반 응답으로 바꾼다.
    return UnifiedCorrectionResponse.model_validate({'upsert': fields, 'remove': list(remove)})


def fixture_wire_patch(legacy, payload):
    # Translate prior test inputs to the wire contract, never production code.
    segments = [s['text'] for s in payload['source_segments']]
    text = '\n'.join(segments)
    spans = _spans(text)
    allowed = {(t['path'], t['local_key']): set(t['source_indices']) for t in payload['allowed_targets'] if t['action']=='upsert'}
    old = {(f['path'],f['local_key']): set(f['quotes']) for f in payload['candidate_fields']}
    rows = []
    for f in legacy.upsert:
        key = (f.path,f.local_key)
        refs = set()
        for q in f.quotes:
            q = q.replace('\r\n','\n')
            matches = _quote_refs(text,spans,q)
            if q in {v.replace('\r\n','\n') for v in old.get(key,())} and not matches & allowed.get(key,set()) and payload['repair_kind']=='semantic':
                continue
            if not matches:
                refs.add(-1)
            else:
                refs.update(matches)
        rows.append(dict(**f.model_dump(exclude={'quotes'},mode='json'), source_indices=sorted(refs)))
    return index_patch(rows, remove=[f.model_dump(mode='json') for f in legacy.remove])


class Model:
    def __init__(self, reviews=(), patches=()):
        self.reviews=iter(reviews); self.patches=iter(patches); self.calls=[]
    def unified_review(self,p):
        self.calls.append(('review',deepcopy(p)))
        r=next(self.reviews)
        if isinstance(r,Exception): raise r
        return r(p)
    def unified_correct(self,p):
        self.calls.append(('correct',deepcopy(p)))
        r=next(self.patches)
        if isinstance(r,Exception): raise r
        r = r(p) if callable(r) else r
        return fixture_wire_patch(r,p) if isinstance(r,StructuredPatch) else r
    def structured_correct(self,*a): pytest.fail('legacy correction invoked')
    def structured_review(self,*a): pytest.fail('legacy review invoked')


def run(template,draft,model,*,text=TEXT,parsed=None,max_corrections=3,budget=None,base=None):
    base=base if base is not None else ProjectState(); old=base.model_dump(); snapshot=draft.model_dump()
    r=review_and_correct_initial(model,template,base,draft,Source(text),parsed=parsed,
        max_corrections=max_corrections,budget=budget if budget is not None else RecoveryBudget(remaining=max_corrections))
    assert base.model_dump()==old and draft.model_dump()==snapshot
    return r


def missing(p): return reply(p,[finding()])

def fixed(): return field(POLICY,review_segments(TEXT)[1],review_segments(TEXT)[1])


def test_already_valid_no_correction(template,simple):
    m=Model([reply]); r=run(template,simple,m)
    assert r.valid and r.attempts==0 and r.reviews==1 and [c[0] for c in m.calls]==['review']


def test_missing_corrected_with_single_common_loop(template,simple):
    m=Model([missing,reply],[patch(fixed())]); r=run(template,simple,m)
    assert r.valid and r.attempts==1 and r.reviews==2
    assert [c[0] for c in m.calls]==['review','correct','review']
    assert r.draft.fields==[simple.fields[0],fixed()]
    assert m.calls[1][1]['allowed_targets']==[dict(path=POLICY,local_key=None,action='upsert',source_indices=[1])]
    assert m.calls[2][1]['previous_review']['changed_targets']==[dict(path=POLICY,local_key=None)]
    assert 'coverage_ledger' not in m.calls[1][1]


@pytest.mark.parametrize('bad,expected',[
    (patch(), 'empty_patch'),
    (patch(field(STORAGE,'90일',review_segments(TEXT)[2])), 'patch_scope_violation'),
    (patch(field(POLICY,'직원만 이용한다.','원문에 없는 인용')), 'invalid_patch_source_indices'),
    (patch(field(POLICY,'직원만 이용한다.',review_segments(TEXT)[2])), 'out_of_scope_source_indices'),
    (patch(field(POLICY,'직원만 이용한다.',review_segments(TEXT)[1],key='fake')), 'patch_scope_violation'),
    (patch(field(POLICY,None,review_segments(TEXT)[1])), 'empty_upsert'),
    (patch(field(POLICY,'직원만 이용한다.',review_segments(TEXT)[1],feature_keys=['fake'])), 'implicit_feature_link_write'),
    (patch(fixed(),fixed()), 'duplicate_or_conflicting_operations'),
    (patch(fixed(),remove=[(POLICY,None)]), 'duplicate_or_conflicting_operations'),
    (patch(remove=[(SUMMARY,None)]), 'patch_scope_violation'),
])
def test_rejects_bad_patch_atomic(template,simple,bad,expected):
    m=Model([missing],[bad]); r=run(template,simple,m,max_corrections=1)
    assert not r.valid and r.draft==simple and r.attempts==1
    assert any(expected in e for e in r.errors)


def test_retry_after_invalid_patch_same_contract(template,simple):
    m=Model([missing,reply],[patch(),patch(fixed())]); r=run(template,simple,m,max_corrections=2)
    assert r.valid and r.attempts==2 and r.reviews==2
    assert m.calls[2][1]['previous_errors']==['empty_patch']


def test_unrelated_uncertainty_has_no_write_permission(template,simple):
    uncertain=finding('uncertain',refs=[2],targets=[],description='저장 조건의 의미 확인 필요')
    m=Model([lambda p:reply(p,[finding(),uncertain]),lambda p:reply(p,[uncertain]),lambda p:reply(p,[uncertain])],[patch(fixed())]); r=run(template,simple,m)
    assert not r.valid and r.draft.fields==[simple.fields[0],fixed()]
    assert r.attempts==1 and r.reason=='unresolved'
    assert len(m.calls[1][1]['allowed_targets'])==1


def test_targetless_read_only_retry_never_writes_without_permission(template,simple):
    u=finding('uncertain',targets=[])
    m=Model([lambda p:reply(p,[u]),reply]); r=run(template,simple,m)
    assert not r.valid and r.draft==simple and r.attempts==0 and r.reviews==2
    assert r.reason=='unresolved' and [c[0] for c in m.calls]==['review','review']


def test_review_transport_failure_can_recover_without_writing(template,simple):
    # Non-retryable test error passes to the one read-only retry, rather than using SDK transport retry.
    m=Model([ModelError('response unavailable',kind='unknown'),reply]); r=run(template,simple,m)
    assert r.valid and r.attempts==0 and r.reviews==2


def test_targetless_retry_can_get_exact_targets(template,simple):
    m=Model([lambda p:reply(p,[finding('uncertain',targets=[])]),missing,reply],[patch(fixed())]); r=run(template,simple,m)
    assert r.valid and r.attempts==1 and r.reviews==3


def test_unaddressed_independent_issue_cannot_disappear(template,simple):
    storage=finding(refs=[2],targets=[target(STORAGE)])
    m=Model([lambda p:reply(p,[finding(),storage]),reply],[patch(fixed())]); r=run(template,simple,m,max_corrections=1)
    assert not r.valid and r.draft==simple and 'unaddressed_prior_findings' in r.errors


def test_independent_issues_one_after_another(template,simple):
    storage=finding(refs=[2],targets=[target(STORAGE)])
    m=Model([lambda p:reply(p,[finding(),storage]),lambda p:reply(p,[storage]),reply],
        [patch(fixed()),patch(field(STORAGE,review_segments(TEXT)[2],review_segments(TEXT)[2]))]); r=run(template,simple,m)
    assert r.valid and r.attempts==2 and r.reviews==3 and len(r.draft.fields)==3


def test_multi_target_issue_is_atomic(template,simple):
    issue=finding(refs=[1,2],targets=[target(POLICY),target(STORAGE)])
    m=Model([lambda p:reply(p,[issue])],[patch(fixed())]); r=run(template,simple,m,max_corrections=1)
    assert not r.valid and r.draft==simple and r.errors[0].startswith('incomplete_issue_patch:')


def test_changed_cell_rejected_by_same_validator(template,simple):
    bad=field(POLICY,'외부인만 이용한다.',review_segments(TEXT)[1])
    def reject(p):
        return reply(p,[finding('distorted',refs=[1],reads=[1],targets=[target(POLICY)])])
    m=Model([missing,reject],[patch(bad)]); r=run(template,simple,m,max_corrections=1)
    assert not r.valid and r.draft==simple and r.errors==('candidate_changed_field_error',)


def test_failed_revalidation_preserves_prior_draft(template,simple):
    m=Model([missing,ModelError('offline',kind='unknown')],[patch(fixed())]); r=run(template,simple,m,max_corrections=1)
    assert not r.valid and r.draft==simple and r.errors==('candidate_review_unavailable',)


def test_incomplete_revalidation_receipt_does_not_adopt(template,simple):
    m=Model([missing,lambda p:reply(p,reviewed_fields=[])],[patch(fixed())]); r=run(template,simple,m,max_corrections=1)
    assert not r.valid and r.draft==simple and r.errors==('candidate_review_unavailable',)


def test_repeated_rejected_candidate_no_second_review(template,simple):
    bad=field(POLICY,'외부인만 이용한다.',review_segments(TEXT)[1])
    def reject(p): return reply(p,[finding('distorted',refs=[1],reads=[1],targets=[target(POLICY)])])
    m=Model([missing,reject],[patch(bad),patch(bad)]); r=run(template,simple,m,max_corrections=3)
    assert not r.valid and r.draft==simple and r.reason=='repeated_candidate' and r.reviews==2 and r.attempts==2


def test_zero_budget_no_correction(template,simple):
    m=Model([missing]); r=run(template,simple,m,budget=RecoveryBudget(remaining=0))
    assert not r.valid and r.attempts==0 and r.reason=='budget_exhausted' and r.draft==simple


@pytest.mark.parametrize('limit',[-1,11,True,1.5])
def test_invalid_limit(template,simple,limit):
    with pytest.raises(ValueError,match='max_corrections'): run(template,simple,Model(),max_corrections=limit)


def test_missing_addition_cannot_overwrite_existing_value(template,simple):
    old=field(POLICY,'직원만 이용한다.',review_segments(TEXT)[1])
    d=StructuredDraft(fields=[*simple.fields,old]); issue=finding(refs=[2],reads=[1],targets=[target(POLICY)])
    m=Model([lambda p:reply(p,[issue]),reply],[patch(field(POLICY,review_segments(TEXT)[2],review_segments(TEXT)[2],mode='append'))]); r=run(template,d,m,max_corrections=1)
    assert r.valid and old.value in r.draft.fields[1].value and review_segments(TEXT)[2] in r.draft.fields[1].value


def test_missing_addition_preserves_value_and_quotes(template,simple):
    old=fixed(); d=StructuredDraft(fields=[*simple.fields,old]); issue=finding(refs=[2],reads=[1],targets=[target(POLICY)])
    updated=old.model_copy(update={'value':old.value+'\n'+review_segments(TEXT)[2],'quotes':[*old.quotes,review_segments(TEXT)[2]]})
    m=Model([lambda p:reply(p,[issue]),reply],[patch(updated)]); r=run(template,d,m,max_corrections=1)
    assert r.valid and r.draft.fields[1]==updated


def test_missing_addition_python_preserves_existing_evidence(template,simple):
    old=fixed(); d=StructuredDraft(fields=[*simple.fields,old]); issue=finding(refs=[2],reads=[1],targets=[target(POLICY)])
    updated=old.model_copy(update={'value':old.value+'\n'+review_segments(TEXT)[2],'quotes':[review_segments(TEXT)[2]]})
    m=Model([lambda p:reply(p,[issue]),reply],[patch(updated)]); r=run(template,d,m,max_corrections=1)
    assert r.valid and r.draft.fields[1].value == updated.value
    assert r.draft.fields[1].quotes == [*old.quotes, review_segments(TEXT)[2]]


def test_structure_invalid_quote_repaired_before_semantic_review(template,simple):
    old=simple.fields[0].model_copy(update={'quotes':['잘못된 원문']})
    d=StructuredDraft(fields=[old]); m=Model([reply],[patch(simple.fields[0])]); r=run(template,d,m)
    assert r.valid and r.draft==simple and [c[0] for c in m.calls]==['correct','review']
    assert m.calls[0][1]['repair_kind']=='structure'


def test_structure_invalid_path_remove_only(template,simple):
    invalid=field('fake.path','직원만 이용한다.',review_segments(TEXT)[1]); d=StructuredDraft(fields=[*simple.fields,invalid])
    m=Model([reply],[patch(remove=[('fake.path',None)])]); r=run(template,d,m,max_corrections=1)
    # The valid source claim cannot be silently discarded. Correction must move it to a legitimate authorized field.
    assert not r.valid and r.draft==d
    assert r.errors==('unplaced_source_fact_unresolved',)


def test_quote_positions_exact_multiline_and_numeric_boundary():
    text='첫 번째 조건.\n두 번째 조건.\n90일 보관한다.'; spans=_spans(text)
    assert _quote_refs(text,spans,'첫 번째 조건.\n두 번째 조건.')=={0,1}
    assert _quote_refs(text,spans,'0일')==set()
    assert _quote_refs(text,spans,'90일')=={2}


def test_multiline_quote_cannot_extend_write_scope(template,simple):
    q='\n'.join(review_segments(TEXT)[1:]); m=Model([missing],[patch(field(POLICY,q,q))]); r=run(template,simple,m,max_corrections=1)
    assert not r.valid and r.errors[0].startswith('out_of_scope_source_indices:')


def test_wrong_classification_move_preserves_fact(template,simple):
    sentence=review_segments(TEXT)[2]; wrong=field(POLICY,sentence,sentence); d=StructuredDraft(fields=[*simple.fields,wrong])
    issue=finding('classification',refs=[2],reads=[1],targets=[target(POLICY,action='remove'),target(STORAGE)])
    m=Model([lambda p:reply(p,[issue]),reply],[patch(field(STORAGE,sentence,sentence),remove=[(POLICY,None)])]); r=run(template,d,m)
    assert r.valid and r.draft.fields==[simple.fields[0],field(STORAGE,sentence,sentence)]


def test_delete_direct_fact_even_with_unsupported_finding_is_rejected(template,simple):
    sentence=review_segments(TEXT)[2]; old=field(STORAGE,sentence,sentence); d=StructuredDraft(fields=[*simple.fields,old])
    issue=finding('unsupported',refs=[],reads=[1],targets=[target(STORAGE,action='remove')])
    m=Model([lambda p:reply(p,[issue])],[patch(remove=[(STORAGE,None)])]); r=run(template,d,m,max_corrections=1)
    assert not r.valid and r.draft==d and r.errors==('direct_source_fact_lost',)


def test_delete_unsupported_invented_value(template,simple):
    old=field(STORAGE,'서버가 매일 삭제한다.',review_segments(TEXT)[2]); d=StructuredDraft(fields=[*simple.fields,old])
    issue=finding('unsupported',refs=[],reads=[1],targets=[target(STORAGE,action='remove')])
    m=Model([lambda p:reply(p,[issue]),reply],[patch(remove=[(STORAGE,None)])]); r=run(template,d,m)
    assert r.valid and r.draft==simple


def test_native_schema_and_gpt_request(template,simple):
    class Client:
        def __init__(self): self.responses=self; self.calls=[]
        def create(self,**kwargs):
            self.calls.append(kwargs)
            body=index_patch([dict(**fixed().model_dump(exclude={'quotes'}),source_indices=[1])]).model_dump(mode='json')
            return SimpleNamespace(status='completed',incomplete_details=None,model='gpt-6-luna',
                output=[SimpleNamespace(type='message',role='assistant',status='completed',content=[SimpleNamespace(type='output_text',text=json.dumps(body))])],
                usage=SimpleNamespace(input_tokens=100,output_tokens=50,total_tokens=150,input_tokens_details=None,output_tokens_details=None))
    client=Client(); adapter=GPTExtractor(GPTSettings('gpt-6-luna'))
    adapter.__dict__['runtime']=GPTRuntime(GPTSettings('gpt-6-luna'),client=client)
    assert adapter.unified_correct({'allowed_targets':[]})==index_patch([dict(**fixed().model_dump(exclude={'quotes'}),source_indices=[1])])
    assert prepare_contract_schema(UnifiedCorrectionResponse,'auto').native is not None
    assert client.calls[0]['text']['format']['strict'] is True
    assert CORRECTION_PROMPT in client.calls[0]['input'][0]['content']


@pytest.mark.parametrize('body',[{}, {'upsert':[]}, {'remove':[]}, {'upsert':[],'remove':[],'extra':True},
                                 {'remove':[],'upsert':[{'path':POLICY,'value':'직원'}]}])
def test_strict_patch_wire_contract(body):
    with pytest.raises(ValidationError): UnifiedCorrectionResponse.model_validate(body)


def test_real_form_facility_multi_target_correction(template):
    # Reproduction of the previously observed KST missing-fact shape, with a
    # deliberately scripted correction. Not a new actual GPT result.
    text=(ROOT/'examples/04_internal_facility_repair_verified.txt').read_text(encoding='utf-8-sig')
    parsed=parse_initial_text(text,template); d=parsed.draft(); segments=review_segments(text)
    src=next(i for i,s in enumerate(segments) if '한국 표준시' in s)
    selected=[f for f in d.fields if f.path=='user_experience.screens.displayed_information' and '생성 시각' in f.value]
    assert len(selected)==2
    def review(p):
        return reply(p,[finding(refs=[src],reads=[f['index'] for f in p['candidate_fields'] if any((f['path'],f['local_key'])==(s.path,s.local_key) for s in selected)],
            targets=[target(s.path,s.local_key) for s in selected],description='화면 한국 표준시 표시 누락')])
    updated=[f.model_copy(update={'value':f.value+'\n모든 시각은 화면에서 한국 표준시로 표시한다.', 'quotes':[*f.quotes,segments[src]]}) for f in selected]
    m=Model([review,reply],[patch(*updated)]); r=run(template,d,m,text=text,parsed=parsed)
    assert r.valid and r.attempts==1 and r.reviews==2
    for old,new in zip(selected,updated):
        assert old.value in new.value
        assert new in r.draft.fields


def test_structure_invalid_path_can_move_through_common_loop(template,simple):
    invalid=field('fake.path','직원만 이용한다.',review_segments(TEXT)[1]); d=StructuredDraft(fields=[*simple.fields,invalid])
    m=Model([missing,reply],[patch(remove=[('fake.path',None)]),patch(fixed())])
    r=run(template,d,m,max_corrections=2)
    assert r.valid and r.attempts==2 and r.reviews==2
    assert m.calls[1][1]['previous_review']['unplaced_source_indices']==[1]
    assert r.draft.fields==[simple.fields[0],fixed()]


def test_new_row_only_exact_identity_and_leaf_allowed(template,simple):
    group='release_scope.features'; key='new:request'
    name=field(group+'.name','요청 등록',review_segments(TEXT)[0],key)
    behavior=field(group+'.behavior_and_value','요청을 등록한다.',review_segments(TEXT)[0],key)
    issue=finding(refs=[0],targets=[target(name.path,key),target(behavior.path,key)])
    m=Model([lambda p:reply(p,[issue]),reply],[patch(name,behavior)])
    r=run(template,simple,m)
    assert r.valid and len(r.draft.fields)==3


def test_no_implicit_field_permission_for_new_row(template,simple):
    group='release_scope.features'; key='new:request'
    name=field(group+'.name','요청 등록',review_segments(TEXT)[0],key)
    priority=field(group+'.priority','P0',review_segments(TEXT)[0],key)
    issue=finding(refs=[0],targets=[target(name.path,key)])
    m=Model([lambda p:reply(p,[issue])],[patch(name,priority)])
    r=run(template,simple,m,max_corrections=1)
    assert not r.valid and r.draft==simple and 'patch_scope_violation' in r.errors[0]


def test_protected_bool_cannot_change_in_unrelated_patch(template):
    text=(ROOT/'examples/01-equipment-reservation.txt').read_text(encoding='utf-8-sig')
    parsed=parse_initial_text(text,template); d=parsed.draft(); segments=review_segments(text)
    old=next(f for f in d.fields if f.path=='release_scope.features.included_in_release')
    index=d.fields.index(old)
    # Model misclassifies a correct explicit boolean; even an authorized write
    # must not flip it. Derive actual source index from original quote.
    src=next(i for i,s in enumerate(segments) if old.quotes[0] in s)
    def review(p):
        idx=next(f['index'] for f in p['candidate_fields'] if f['path']==old.path and f['local_key']==old.local_key)
        return reply(p,[finding('distorted',refs=[src],reads=[idx],targets=[target(old.path,old.local_key)])])
    bad=old.model_copy(update={'value':not old.value})
    m=Model([review],[patch(bad)]); r=run(template,d,m,text=text,parsed=parsed,max_corrections=1)
    assert not r.valid and r.errors[0].startswith('protected_literal_regression:')


def test_no_quote_only_semantic_progress(template,simple):
    issue=finding('distorted',refs=[0],reads=[0],targets=[target(SUMMARY)])
    m=Model([lambda p:reply(p,[issue])],[patch(simple.fields[0])]); r=run(template,simple,m,max_corrections=1)
    assert not r.valid and r.errors==('no_semantic_progress',)
