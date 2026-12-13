# 손실 없는 전송과 중복 재검토 방지 기능을 검사하며 모델 응답은 모의 데이터다.
from copy import deepcopy
import json
from types import SimpleNamespace as NS
from pathlib import Path

import pytest

from core.planning_logic import review_segments
from core.review_transport import _key
from core.semantic_transport import (
    INSTRUCTION, compact_semantic_payload, compact_recheck_source,
    expand_recheck_source, source_partition_gaps, restore_partitioned_source,
)
from providers.common.transport import serialize_payload
from providers.gpt.request_transport import (
    LEDGER_FORMAT, compact_accuracy_ledger, expand_accuracy_ledger,
)


def make_payload(source=None, *, shared=False):
    if source is None:
        source = '\r\n' + '\r\n\t'.join(
            f'항목 {n}: 담당자는 요청을 확인하고 기존 기록과 상태를 유지하며 승인 결과를 사용자에게 알린다.'
            for n in range(100)) + '\n '
    segments = review_segments(source)
    if shared:
        text = '기존 기록과 원문에 명시된 사용자의 권한을 유지한다. ' * 12
        document = {'values': [text]*30}
        draft = [{'path':'overview.summary','local_key':None,'value':text}]*15
    else:
        document = {'summary':'단일 값'}
        draft = [{'path':'overview.summary','local_key':None,'value':'단일 값'}]
    ledger = [{'fact_id':f'S{n:04d}-F01','source_ref':n,'description':s,
        'disposition':'represented','targets':[{'path':'overview.summary','item':None}],
        'issue_ids':[]} for n,s in enumerate(segments)]
    return {'review_phase':'accuracy','source_text':source,'source_segments':[
        {'index':n,'text':s} for n,s in enumerate(segments)], 'candidate_json':document,
        'current_draft':draft,'coverage_ledger':ledger,'previous_context':'',
        'missing_issues':[],'field_audit_required':True}


def encode(payload):
    wire = compact_semantic_payload(payload,'AccuracyVerdict',review=True)
    return compact_accuracy_ledger(payload,wire,INSTRUCTION)


@pytest.mark.parametrize('shared',[False,True])
@pytest.mark.parametrize('kind',['initial','final','replan'])
def test_accuracy_source_exact_roundtrip_and_size(shared,kind):
    p=make_payload(shared=shared)
    p['verification_kind']='initial' if kind=='initial' else 'final'
    if kind=='replan':
        p['repair_replan']={'affected_issue_ids':['SI-1'],'read_only_alternatives':[
            {'path':'overview.summary','local_key':None,'action':'upsert'}]}
    p['candidate_json']['types']=[None,False,0,True,1,1.0,'',[],{},'<>&😀']
    before=deepcopy(p)
    wire,guidance=encode(p)
    assert wire['transport_format']==LEDGER_FORMAT
    assert 'source_gaps' in wire and 'source_text' not in wire['payload']
    assert bool(wire['shared_values'])==shared
    assert _key(expand_accuracy_ledger(json.loads(serialize_payload(wire))))==_key(before)
    assert p==before and wire['payload']['source_segments']==p['source_segments']
    assert 'source_gaps' in guidance
    # Compare against the identical ledger format with the duplicate original text restored.
    old=deepcopy(wire); old.pop('source_gaps');old['payload']['source_text']=p['source_text']
    old_guidance=guidance.rsplit('\nsource_gaps가 제공되면',1)[0]
    assert (len(serialize_payload(old).encode())+len(old_guidance.encode())
            -len(serialize_payload(wire).encode())-len(guidance.encode()))>=1000
    assert _key(expand_accuracy_ledger(old))==_key(before)


@pytest.mark.parametrize('kind',['missing','wrong_index','reordered','wrong_text','extra','not_list','empty'])
def test_malformed_segments_do_not_remove_source(kind):
    p=make_payload()
    if kind=='missing': p['source_segments'].pop()
    elif kind=='wrong_index': p['source_segments'][0]['index']=100
    elif kind=='reordered': p['source_segments'].reverse()
    elif kind=='wrong_text': p['source_segments'][0]['text']+=' 다름'
    elif kind=='extra': p['source_segments'][0]['extra']=True
    elif kind=='not_list': p['source_segments']='invalid'
    elif kind=='empty': p['source_segments']=[]
    assert source_partition_gaps(p) is None
    wire,_=encode(p)
    assert 'source_gaps' not in wire
    assert wire.get('payload',wire)['source_text']==p['source_text']
    if wire.get('transport_format')==LEDGER_FORMAT:
        assert _key(expand_accuracy_ledger(wire))==_key(p)


@pytest.mark.parametrize('kind',['coverage','adjudicate','recheck','candidate_validation','connection','partial_retry','encoded'])
def test_other_phases_and_recovery_keep_existing_transport(kind):
    p=make_payload(shared=True)
    if kind in ('coverage','adjudicate','recheck'): p['review_phase']=kind
    elif kind=='partial_retry': p['retry_field_indices']=[0]
    elif kind=='encoded': p['transport_format']='other_format'
    else: p['recovery_feedback']={'kind':kind,'issues':['실패']}
    prior=compact_semantic_payload(p,'AccuracyVerdict',review=True)
    actual,g=compact_accuracy_ledger(p,prior,INSTRUCTION)
    assert actual is prior and g==INSTRUCTION


@pytest.mark.parametrize('source',['  반복. 반복.\n\t반복.  ','\r\n A\r\n\tB\n C  ','😀。\r\n 가나다！  <>&?  ','문장 사이 공백 없음','앞\u00a0뒤\r\n끝'])
def test_partition_preserves_literal_text(source):
    p=make_payload(source)
    gaps=source_partition_gaps(p)
    assert gaps is not None
    assert all(not gap.strip() for gap in gaps)
    assert restore_partitioned_source(p,gaps)==source


def test_small_payload_does_not_add_source_representation():
    p=make_payload('짧은 원문.')
    wire,_=encode(p)
    assert 'source_gaps' not in wire


def test_recheck_existing_source_transport_still_roundtrips():
    p=make_payload(shared=True);p['review_phase']='recheck'
    before=deepcopy(p)
    wire=compact_semantic_payload(p,'RecheckVerdict',review=True)
    compact,_=compact_recheck_source(p,wire,INSTRUCTION)
    assert compact['transport_format']=='semantic_recheck_source_v1'
    assert _key(expand_recheck_source(compact))==_key(before) and p==before


@pytest.mark.parametrize('shared',[False,True])
def test_source_restore_mismatch_falls_back(monkeypatch,shared):
    import providers.gpt.request_transport as t
    p=make_payload(shared=shared)
    original=t.expand_accuracy_ledger
    def corrupt(w):
        v=original(w)
        if 'source_gaps' in w:v['source_text']+='!'
        return v
    monkeypatch.setattr(t,'expand_accuracy_ledger',corrupt)
    wire,_=encode(p)
    assert 'source_gaps' not in wire and _key(original(wire))==_key(p)


@pytest.mark.parametrize('ambiguous',[False,True])
@pytest.mark.parametrize('second_candidate_changed',[False,True])
def test_relevant_ledger_reuses_only_same_invocation_lookup(monkeypatch,ambiguous,second_candidate_changed):
    import extraction.semantic_reviewer as r
    parent='data_rules.fields'; path=parent+'.source'
    counts=[]
    def row_matches(state, group, key, aliases):
        counts.append((group,key))
        return state.matches.get((group,key),set())
    monkeypatch.setattr(r,'row_matches',row_matches)
    monkeypatch.setattr(r,'candidate_aliases',lambda *a:{})
    state=NS(matches={(parent,'R1'):{'R1','R2'} if ambiguous else {'R1'},(parent,'item'):{'R1'}})
    template=NS(rows={parent:{}})
    ledger=[{'source_ref':n,'targets':[{'path':path,'item':'R1'}]} for n in range(50)]
    ledger.append({'source_ref':99,'targets':[]})
    changes=[{'path':path,'local_key':'item'}]
    issues=[NS(source_indices=[99])]
    result=r.relevant_ledger(ledger,changes,issues,template=template,draft=NS(),state=state)
    assert result==(ledger[-1:] if ambiguous else ledger)
    assert len(counts)==(1 if ambiguous else 2)
    if second_candidate_changed:
        state.matches[(parent,'R1')]={'R2'}
    counts.clear()
    again=r.relevant_ledger(ledger,changes,issues,template=template,draft=NS(),state=state)
    assert again==(ledger[-1:] if ambiguous or second_candidate_changed else ledger)
    assert counts


@pytest.mark.parametrize('kind',['partial_salvage','disputed_append'])
@pytest.mark.parametrize('repeat',[False,True])
def test_duplicate_recheck_guard_in_actual_coordinator(monkeypatch,kind,repeat):
    import extraction.semantic_coordinator as co
    from extraction.structured_contracts import StructuredDraft,StructuredField,SemanticIssue,StructuredVerdict,StructuredPatch
    p,q='overview.summary','goals.expected_change'
    def draft(a,b):return StructuredDraft(fields=[StructuredField(path=p,value=a),StructuredField(path=q,value=b)])
    before=draft('a','b'); a=draft('changed','b'); b=draft('changed','extra')
    narrowed=a if repeat else draft('new','b')
    def issue(desc,path,kind='missing'):
        return SemanticIssue(kind=kind,description=desc,source_indices=[0],targets=[dict(path=path,local_key=None,action='upsert')])
    def verdict(*items):return StructuredVerdict(valid=not items,issues=list(items))
    initial=verdict(issue('first',p),issue('second',q))
    bad_a=verdict(issue('A rejected',p,'unsupported'))
    bad_b=verdict(issue('B rejected',q,'unsupported'))
    good=verdict()
    baseline=NS(state=NS(),tag='base');ca=NS(state=NS(),tag='a');cb=NS(state=NS(),tag='b');cn=NS(state=NS(),tag='narrowed')
    budget=NS(remaining=3,review_remaining=1 if kind=='disputed_append' else 0,final_completion_repair_used=False)
    calls=[];events=[];attempts=[]
    class Reviewer:
        def __init__(self,*args):
            self.scoped=True;self.field_audit_required=False;self.segments=['source'];self.ledger=[];self.explicit_links={}
            self.completion_auditor=NS(allow_form_completion=False)
        def review(self,*args):return initial
        def recheck(self,c,d,*args,**kw):
            calls.append(d)
            if c is ca:return bad_a
            if c is cb:return bad_b
            return good
        def reconcile_prior_classification(self,v,*args):return v
    def run(fn,req,schema,stage,*,check,**kw):
        attempts.append(req)
        assert not check('a' if len(attempts)==1 else 'b')
    def validate(raw,**kw):return NS(errors=[],candidate=ca if raw=='a' else cb,draft=a if raw=='a' else b,patch=StructuredPatch())
    def salvage(*args,**kw):
        if kind=='partial_salvage' and len(attempts)==2:
            return StructuredPatch(),cn,NS(normalized=narrowed),set()
        return None
    def trim(*args):return StructuredPatch() if len(attempts)==2 else None
    def change_errors(old,new,*args,**kw):return [(i,{(i.targets[0].path,None)}) for i in new.issues]
    for name,value in {'SemanticReviewer':Reviewer,'run_model_stage':run,'validate_semantic_correction':validate,
        'build_correction_plan':lambda *a,**k:NS(allowed={(p,None,'upsert'),(q,None,'upsert')},warnings=[]),
        'correction_request':lambda *a,**k:{'repair_targets':[]},'new_change_errors':change_errors,
        'salvage_semantic_patch':salvage,'independent_completion_appends':lambda *a: {(q,None)} if kind=='disputed_append' and len(attempts)==2 else set(),
        'trim_disputed_completion_appends':trim,'checked_semantic_draft':lambda *a:(narrowed,[]),
        'inspect_candidate':lambda *a:(cn,NS(problems=[],normalized=narrowed)),
        'verified_final_completion_gaps':lambda *a:False}.items():monkeypatch.setattr(co,name,value)
    processor=NS(model=NS(supports_independent_semantic_recovery=True,structured_correct=None),template=NS(),fields={})
    result,notes=co.review_and_repair(processor,NS(),before,baseline,NS(text='source'),0,6,{},budget,lambda e,d:events.append((e,d)))
    skipped=[d for e,d in events if e=='structured_semantic_duplicate_recheck_skipped']
    if repeat:
        assert len(skipped)==1 and skipped[0]['path']==kind
        assert calls==[a,b] and result is baseline and notes
        # A third generated candidate can be identical to B and is blocked by
        # the preexisting main duplicate guard; no extra recheck is performed.
        assert budget.review_remaining==(1 if kind=='disputed_append' else 0)
    else:
        assert not skipped and calls==[a,b,narrowed] and result is cn and not notes



def test_independent_assessment_reuses_read_catalog_but_not_verdict(monkeypatch):
    import extraction.semantic_reviewer as r
    from extraction.structured_contracts import (
        SemanticIssue, StructuredVerdict, IssueAuditVerdict, hold_issue, issue_id,
    )
    issue=SemanticIssue(kind='missing',description='missing fact',source_indices=[0],targets=[
        dict(path='overview.summary',local_key=None,action='upsert')])
    verdict=StructuredVerdict(valid=False,issues=[issue])
    held=hold_issue(issue,'proof insufficient')
    response=IssueAuditVerdict.model_validate({'assessments':[{
        'issue_id':issue_id(issue),'decision':'confirmed','basis':'explicit','source_indices':[0],
        'current_claim':'current value','source_claim':'missing fact',
        'locations':[{'path':'overview.summary','item':None}], 'reason':'test proof'}]})
    calls=[]; catalog_calls=[]; checks=[]; consumes=[]; applied=[]
    def catalog(*args):
        catalog_calls.append(args)
        return {'overview.summary':[None]}
    def apply(resp,old,*args):
        applied.append(old)
        return StructuredVerdict(valid=False,issues=[held if len(applied)==1 else issue])
    for name,fn in {'candidate_aliases':lambda *a:{},'assessment_read_locations':catalog,
            'issue_risk':lambda *a:'test','assessment_errors':lambda *a:[],
            'normalize_assessment_locations':lambda v,*a:v,'apply_assessments':apply,
            'build_correction_plan':lambda *a,**k:NS(original_allowed={('overview.summary',None,'upsert')})}.items():
        monkeypatch.setattr(r,name,fn)
    obj=r.SemanticReviewer.__new__(r.SemanticReviewer)
    obj.template=NS();obj.window='missing fact';obj.segments=['missing fact'];obj.trace=None
    obj.budget=NS(remaining=3,review_remaining=1)
    obj.review_recovery_available=lambda **kw:True
    obj.consume_review_recovery=lambda:consumes.append(True)
    def call(phase,req,check,**kw):
        assert phase=='adjudicate'
        calls.append(req)
        assert req['assessment_read_locations']=={'overview.summary':[None]}
        assert not check(response)
        checks.append(True)
        # Simulate mutation by a downstream consumer; the next request must
        # be rebuilt with an independent read-only copy of the exact catalog.
        req['assessment_read_locations']['overview.summary'].append('invalid')
        return kw['normalize_receipt'](response)
    obj.call_review=call
    result=obj.adjudicate(verdict,[issue],{},NS(state=NS()),NS())
    assert result==verdict and len(catalog_calls)==1
    assert len(calls)==len(checks)==len(applied)==2 and len(consumes)==1
    assert 'recovery_feedback' not in calls[0] and 'recovery_feedback' in calls[1]


def test_stage5_gpt_sdk_transport_roundtrip_without_api():
    # This test requires the real project runtime and existing fake SDK Client.
    from extraction.structured_contracts import AccuracyVerdict
    from providers.gpt.runtime import GPTRuntime, GPTSettings
    from tests.test_gpt_runtime import Client, response
    p=make_payload(shared=True)
    expected=AccuracyVerdict(valid=True,issues=[],missing_checks=[])
    client=Client(response(expected.model_dump_json()))
    runtime=GPTRuntime(GPTSettings('gpt-6-luna'),client=client)
    events=[]
    result=runtime.request(p,'system','task',AccuracyVerdict,review=True,
        trace=lambda name,data:events.append((name,data)))
    assert result==expected and len(client.calls)==1
    sent=client.calls[0]['input'][1]['content'].split('\n',1)[1].rsplit('\n',1)[0]
    wire=json.loads(sent)
    assert wire['transport_format']==LEDGER_FORMAT and 'source_gaps' in wire
    assert _key(expand_accuracy_ledger(wire))==_key(p)
    diagnostic=next(data for name,data in events if name=='semantic_input_transport')
    assert diagnostic['wire_utf8_bytes']==len(sent.encode('utf-8'))
    assert diagnostic['wire_utf8_bytes']+diagnostic['instruction_utf8_bytes']<diagnostic['original_utf8_bytes']
