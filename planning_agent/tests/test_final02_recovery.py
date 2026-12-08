"""Actual FINAL02 correction replay and conservative cross-domain recovery checks.

No live API. The recorded patch is not a successful end-to-end model run;
classification prompts still require future live validation. Mock receipts in
scope tests exercise existing independent-review contracts, not GPT quality.
"""
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
import json

import pytest

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import Template, ProjectState
from providers.gpt.contract_guidance import _COMPLETION_DEFINITION_BOUNDARY, guide_request
from core.object_contract import EXTRACT_PROMPT, CORRECT_PROMPT, SEMANTIC_INDEXED_CORRECT_PROMPT
from extraction.completion_coverage import (
    CompletionAuditor, CompletionCoverageReview, CompletionInventory,
    INVENTORY_PROMPT, COVERAGE_PROMPT, REFERENCE_CLASSIFICATION_PROMPT,
    REFERENCE_COVERAGE_PROMPT, REFERENCE_SCOPED_COVERAGE_PROMPT,
    condition_records,
)
from extraction.semantic_correction import build_correction_plan, ungrounded_patch_targets
from extraction.semantic_reviewer import REVIEW_PROMPTS
from extraction.semantic_validator import validate_semantic_correction
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import StructuredDraft, StructuredField, StructuredPatch, StructuredPatchTarget, StructuredVerdict
from tests.test_completion_classification_conflict import (
    DOC, TEXT, WireAdapter, make_inventory, make_receipt,
)

ROOT = Path(__file__).resolve().parents[1]
PATH = 'policies.open_considerations'
POLICY = 'policies.behavior_and_state_changes'
TARGET = (PATH, None)


@pytest.fixture(scope='module')
def recorded():
    f = json.loads((ROOT/'tests/fixtures/gpt_final02_replay.json').read_text(encoding='utf-8'))
    source = Source(f['source'])
    assert source.digest == f['source_sha256']
    t = Template(ROOT/'templates/planning-template.json')
    d = StructuredDraft.model_validate(f['initial'])
    c, report = inspect_candidate(t, ProjectState(), d, source, 0, len(source.text))
    assert not report.issues
    return f, source, t, report.normalized, c


def test_real_final02_patch_is_no_longer_filtered_but_still_needs_semantic_review(recorded):
    f, source, t, draft, candidate = recorded
    patch = StructuredPatch.model_validate(f['patch'])
    verdict = StructuredVerdict.model_validate(f['verdict'])
    segments = review_segments(source.text)
    plan = build_correction_plan(verdict,t,len(segments),draft,candidate.state,scoped=True)
    events = []
    before = draft.model_copy(deep=True)
    result = validate_semantic_correction(patch,template=t,base=ProjectState(),draft=draft,
        previous_state=candidate.state,verdict=verdict,plan=plan,source=source,start=0,end=len(source.text),
        segments=segments,scoped=True,field_audit_required=True,revision=0,
        trace=lambda name,data:events.append((name,deepcopy(data))))
    assert not result.errors
    assert result.draft is not None and result.patch is not None
    assert draft == before  # no in-place changes or hidden commit
    old = next(x for x in draft.fields if x.path == PATH)
    expected = next(x for x in patch.upsert if x.path == PATH)
    actual = next(x for x in result.draft.fields if x.path == PATH)
    assert len(old.value) == 3 and len(actual.value) == 2
    assert actual.value == expected.value and actual.quotes == expected.quotes
    assert next(x for x in result.draft.fields if x.path == POLICY) == next(x for x in draft.fields if x.path == POLICY)
    assert not any(name == 'structured_semantic_validation_filtered' for name,_ in events)
    assert [PATH,None] in f['previous_invalid_evidence_targets']
    # The legacy check without a verified draft still rejects the same evidence.
    assert TARGET in ungrounded_patch_targets(patch,verdict,t,segments)
    assert TARGET not in ungrounded_patch_targets(patch,verdict,t,segments,draft=draft)


@pytest.mark.parametrize('fault', ['none','new_value','wrong_quote','missing_retained_quote','reorder',
    'empty','duplicate','append','different_issue','wrong_source','missing_duplicate','changed_duplicate',
    'duplicate_quote_missing','remove_duplicate_field','unrelated_retained_quote','remove_wrong_item',
    'no_draft','nonlist','feature_keys','original_quote_missing'])
def test_list_evidence_is_narrow_and_preserves_actual_values(recorded, fault):
    f,source,t,draft,_ = recorded
    draft = draft.model_copy(deep=True)
    verdict = StructuredVerdict.model_validate(f['verdict'])
    verdict.issues = [i for i in verdict.issues if any(x.path==PATH for x in i.targets)]
    patch = StructuredPatch(upsert=[next(x for x in StructuredPatch.model_validate(f['patch']).upsert if x.path==PATH)])
    old = next(x for x in draft.fields if x.path==PATH)
    preserved = next(x for x in draft.fields if x.path==POLICY)
    changed = patch.upsert[0]
    if fault=='new_value': changed.value.append('미정이 아닌 새로운 조건')
    elif fault=='wrong_quote': changed.quotes=['원문에 없는 인용']
    elif fault=='missing_retained_quote': changed.quotes=changed.quotes[:1]
    elif fault=='reorder': changed.value=changed.value[::-1]
    elif fault=='empty': changed.value=[]
    elif fault=='duplicate': changed.value.append(changed.value[0])
    elif fault=='append': changed.mode='append'
    elif fault=='different_issue': verdict.issues[0].kind='missing'
    elif fault=='wrong_source': verdict.issues[0].source_indices=[0]
    elif fault=='missing_duplicate': draft.fields=[x for x in draft.fields if x.path!=POLICY]
    elif fault=='changed_duplicate': patch.upsert.append(preserved.model_copy(deep=True))
    elif fault=='duplicate_quote_missing': preserved.quotes=[q for q in preserved.quotes if old.value[-1] not in q]
    elif fault=='remove_duplicate_field': patch.remove=[StructuredPatchTarget(path=POLICY,local_key=None)]
    elif fault=='unrelated_retained_quote': changed.quotes.append('사내 촬영 장비 예약 관리')
    elif fault=='remove_wrong_item': changed.value=old.value[:1];changed.quotes=changed.quotes[:1]
    elif fault=='no_draft': draft=None
    elif fault=='nonlist': changed.value='새 문자열'
    elif fault=='feature_keys': changed.feature_keys=['FEAT-001']
    elif fault=='original_quote_missing': old.quotes=[q for q in old.quotes if old.value[-1] not in q]
    bad = ungrounded_patch_targets(patch,verdict,t,review_segments(source.text),draft=draft)
    assert (TARGET in bad)==(fault!='none')


@pytest.mark.parametrize('domain', ['도서 대여','교육 신청','재고 조정'])
def test_exact_redundant_list_removal_generalizes(domain):
    t=Template(ROOT/'templates/planning-template.json')
    keep=f'{domain} 인증 방식은 미정이다.'
    remove=f'{domain} 기록은 분 단위로 관리한다.'
    text=keep+' '+remove
    before=StructuredDraft(fields=[
        StructuredField(path=PATH,local_key=None,mode='set',value=[keep,remove],quotes=[keep,remove],feature_keys=[]),
        StructuredField(path=POLICY,local_key=None,mode='set',value=remove,quotes=[remove],feature_keys=[]),
    ])
    patch=StructuredPatch(upsert=[StructuredField(path=PATH,local_key=None,mode='set',value=[keep],quotes=[keep],feature_keys=[])])
    verdict=StructuredVerdict.model_validate({'valid':False,'issues':[{'kind':'classification',
        'description':'확정 정책이 미정 목록에 중복되어 있음','source_indices':[1],
        'targets':[{'path':PATH,'local_key':None,'action':'upsert'}]}]})
    assert not ungrounded_patch_targets(patch,verdict,t,review_segments(text),draft=before)


@pytest.mark.parametrize('prompt', [EXTRACT_PROMPT,CORRECT_PROMPT,SEMANTIC_INDEXED_CORRECT_PROMPT,
    INVENTORY_PROMPT,COVERAGE_PROMPT,REFERENCE_CLASSIFICATION_PROMPT,REFERENCE_COVERAGE_PROMPT,
    REFERENCE_SCOPED_COVERAGE_PROMPT,*REVIEW_PROMPTS.values()])
def test_same_classification_boundary_is_sent_once(prompt):
    assert _COMPLETION_DEFINITION_BOUNDARY not in prompt
    payload = {}
    wire, task = guide_request(payload, prompt, "InitialSlotResponse", review=False)
    assert wire == payload
    assert task == prompt + "\n" + _COMPLETION_DEFINITION_BOUNDARY
    assert guide_request(payload, task, "InitialSlotResponse", review=False) == (payload, task)


def scope_setup():
    inv=make_inventory(); facts=condition_records(inv)
    response=CompletionCoverageReview(checks=[make_receipt(facts[0],'covered'),make_receipt(facts[1],'missing')])
    def scoped(p):
        return CompletionCoverageReview(checks=[make_receipt(f,'covered') for f in p['source_conditions']])
    model=WireAdapter(inv,response,recheck=scoped)
    b=RecoveryBudget(5); a=CompletionAuditor(model,budget=b)
    ctx={};a.audit(TEXT,DOC,context=ctx)
    assert b.remaining==4 and len(model.requests)==3
    assert set(next(iter(a.classification_revisions.values())))=={'S0-F0'}
    return a,model,b,ctx


def test_disjoint_independent_reclassification_does_not_reuse_stale_receipt():
    a,m,b,ctx=scope_setup()
    record=dict(ctx['S1-F0'],review_reason='독립 분류 이견')
    old_reviews=deepcopy(a.reviews)
    result=a.reconcile_scoped(TEXT,DOC,DOC,[record])
    assert b.remaining==2 and len(m.requests)==5  # caller still needs its reserved recheck
    assert set(result)=={'S1-F0'} and result['S1-F0']['receipt']['decision']=='covered'
    assert set(next(iter(a.classification_revisions.values())))=={'S0-F0','S1-F0'}
    assert a.reviews==old_reviews  # partial results never populate the full cache
    assert m.requests[-2][0]['disputed_fact_ids']==['S1-F0']
    assert [f['fact_id'] for f in m.requests[-1][0]['source_conditions']]==['S1-F0']


@pytest.mark.parametrize('fault',['prior_fact','budget','full_revision','different_source','different_features','bad_receipt','duplicate_fact'])
def test_disjoint_recovery_does_not_bypass_original_guards(fault):
    a,m,b,ctx=scope_setup()
    doc=deepcopy(DOC);text=TEXT;record=dict(ctx['S1-F0'],review_reason='독립 분류 이견')
    if fault=='prior_fact':
        record=dict(ctx['S0-F0'],review_reason='반복 조정')
        record['receipt']=make_receipt(record['fact'],'missing').model_dump(mode='json')
    elif fault=='budget':b.remaining=1
    elif fault=='full_revision':a.classification_revisions[next(iter(a.classification_revisions))]=None
    elif fault=='different_source':text+=' 추가 원문.'
    elif fault=='different_features':doc['release_scope']['features'][0]['name']='다른 기능'
    elif fault=='bad_receipt':record['receipt']=dict(record['receipt'],source_quotes=['잘못된 원문'])
    records=[record,deepcopy(record)] if fault=='duplicate_fact' else [record]
    before=deepcopy(a.inventories);review=deepcopy(a.reviews);count=len(m.requests);remaining=b.remaining
    with pytest.raises(ModelError) as exc:a.reconcile_scoped(text,doc,DOC,records)
    assert 'completion_recheck_disagreement' in exc.value.issues
    assert a.inventories==before and a.reviews==review and len(m.requests)==count and b.remaining==remaining


def test_actual_final02_budget_is_still_protected(recorded):
    f,source,t,draft,candidate=recorded
    groups=defaultdict(list)
    for fact in f['completion']['facts']:
        if fact['fact_id'].startswith('S'):
            groups[fact['source_ref']].append({k:v for k,v in fact.items() if k not in ('source_ref','fact_id')})
    inv=CompletionInventory(segments=[{'source_ref':i,'facts':fs} for i,fs in sorted(groups.items())])
    class NoCalls:
        supports_completion_coverage=True
        def completion_inventory(self,*a):pytest.fail('API call must be blocked')
        def review_completion_coverage(self,*a):pytest.fail('API call must be blocked')
    from extraction.completion_coverage import _inventory_request,_request_key,features
    doc=t.export(candidate.state)
    key=_request_key(_inventory_request(source.text,review_segments(source.text),features(doc),{}))
    a=CompletionAuditor(NoCalls(),budget=RecoveryBudget(f['previous_recovery']['remaining']))
    a.inventories[key]=inv
    a.classification_revisions[key]=set(f['prior_reclassified_ids'])
    facts={f['fact_id']:f for f in condition_records(inv)}
    receipt=next(c for c in f['completion']['review']['checks'] if c['decision']=='missing' and c['fact_id'] in facts and c['fact_id'] not in f['prior_reclassified_ids'])
    with pytest.raises(ModelError) as exc:a.reconcile_scoped(source.text,doc,doc,[{'fact':facts[receipt['fact_id']],'receipt':receipt,'review_reason':'재검토'}])
    assert 'completion_recheck_disagreement' in exc.value.issues and a.budget.remaining==1
