# 마지막 채택 초안에서 재계획하는 동작을 검사하며 기록 종료 이후의 응답은 모의 데이터다.
from copy import deepcopy
from pathlib import Path
import json
from types import SimpleNamespace as NS
import pytest

from extraction.semantic_correction import build_correction_plan
from extraction.semantic_replanning import classification_replan_scope, verified_replan
from extraction.structured_contracts import SemanticIssue, StructuredDraft, StructuredVerdict, hold_issue, issue_id

ROOT = Path(__file__).resolve().parents[1]
P = 'policies.open_considerations'
S = 'data_rules.fields.source'
U = 'overview.summary'
K = '시설 코드'
STALE = (P, None, 'upsert')
DEST = (S, K, 'upsert')


def finding(text, path=P, key=None, refs=(177,), kind='missing', action='upsert'):
    return SemanticIssue(kind=kind, description=text, source_indices=list(refs),
                         targets=[dict(path=path, local_key=key, action=action)])


def verdict(*issues):
    return StructuredVerdict(valid=not issues, issues=list(issues))


def target(right):
    return dict(zip(('path','local_key','action'),right))


@pytest.fixture
def case():
    raw = json.loads((ROOT/'tests/fixtures/semantic_replan_fix02.json').read_text(encoding='utf8'))
    old = StructuredVerdict.model_validate(raw['prior_verdict'])
    rejected = hold_issue(SemanticIssue.model_validate(raw['classification']), 'independent proof insufficient')
    draft = StructuredDraft.model_validate(raw['initial'])
    template = NS(fields={P:'list', S:'text', U:'text', 'data_rules.fields.name':'text'},
                  rows={'data_rules.fields':{}})
    state = NS(rows={}, cells={}, public_ids={})
    return NS(raw=raw, old=old, bad=[(rejected,{STALE[:2]})], draft=draft, template=template,
              state=state, changes=raw['rejected_changes'])


def plan(c, v):
    return build_correction_plan(v,c.template,275,c.draft,c.state,scoped=True)


def scope(c):
    return classification_replan_scope(c.old,plan(c,c.old),c.bad,c.changes,c.draft,c.template,275)


def rerouted(c):
    v=c.old.model_copy(deep=True)
    for i in v.issues:
        if any(t.path==P for t in i.targets):
            i.targets=[type(i.targets[0]).model_validate(target(DEST))]
    return v


def test_recorded_failure_hints_new_existing_field_without_granting_rights(case):
    before=deepcopy((case.old,case.bad,case.draft))
    s=scope(case)
    assert s.stale=={STALE} and s.alternatives=={DEST}
    assert s.affected_ids=={issue_id(i) for i in case.old.issues}
    assert s.source_indices==(177,188)
    assert plan(case,case.old).allowed=={STALE}
    assert not case.bad[0][0].targets
    assert s.request_context()['read_only_alternatives']==[target(DEST)]
    assert (case.old,case.bad,case.draft)==before


@pytest.mark.parametrize('fault', ['multiple_bad','regression','no_refs','invalid_ref','no_overlap','missing_prior_ref',
    'single_target','remove','unknown_field','new_row','changed_alternative','no_affected','no_change',
    'held_prior','other_prior_kind','unrelated_same_target','completion_prior','identity_target','relation_target',
    'system_target','completion_target','empty_alternative','already_allowed','held_alternative','multi_prior_target'])
def test_replan_trigger_is_narrow_and_read_only(case,fault):
    i,affected=case.bad[0]; old=case.old.issues[0]
    if fault=='multiple_bad': case.bad.append((i,affected))
    elif fault=='regression': i.kind='regression'
    elif fault=='no_refs': i.source_indices=[]
    elif fault=='invalid_ref': i.source_indices=[177,275]
    elif fault=='no_overlap': i.source_indices=[188]
    elif fault=='missing_prior_ref': old.source_indices=[177,200]
    elif fault=='single_target': i._held_targets=i._held_targets[:1]
    elif fault=='remove': i._held_targets[1].action='remove'
    elif fault=='unknown_field': i._held_targets[1].path='unknown.field'
    elif fault=='new_row': i._held_targets[1].local_key='new'
    elif fault=='changed_alternative': case.changes.append(dict(path=S,local_key=K))
    elif fault=='no_affected': case.bad=[(i,set())]
    elif fault=='no_change': case.changes=[]
    elif fault=='held_prior': case.old.issues[0]=hold_issue(old,'uncertain')
    elif fault=='other_prior_kind': old.kind='classification'
    elif fault=='unrelated_same_target': case.old.issues.append(finding('different fact',refs=(200,)))
    elif fault=='completion_prior': old._completion_gap=True
    elif fault=='identity_target': i._held_targets[1].path='data_rules.fields.name'
    elif fault=='relation_target': i._held_targets[1].path='data_rules.fields.related_features'
    elif fault=='system_target': i._held_targets[1].path='release_scope.features.id'
    elif fault=='completion_target': i._held_targets[1].path='release_scope.features.done_criteria'
    elif fault=='empty_alternative': next(f for f in case.draft.fields if (f.path,f.local_key)==DEST[:2]).value=None
    elif fault=='already_allowed': case.old.issues.append(finding('existing other issue',S,K))
    elif fault=='held_alternative': case.old.issues.append(hold_issue(finding('held other issue',S,K),'uncertain'))
    elif fault=='multi_prior_target': old.targets.append(type(old.targets[0]).model_validate(target(DEST)))
    assert scope(case) is None


def test_verified_scope_changes_only_after_independent_fresh_verdict(case):
    s=scope(case); fresh=rerouted(case); before=deepcopy((case.old,fresh,case.draft))
    assert not fresh.valid and plan(case,fresh).allowed=={DEST}
    assert verified_replan(case.old,plan(case,case.old),fresh,plan(case,fresh),s)
    assert len({issue_id(i) for i in fresh.issues})==len(case.old.issues)
    assert not {issue_id(i) for i in fresh.issues}&s.affected_ids
    assert (case.old,fresh,case.draft)==before


@pytest.mark.parametrize('fault', ['unchanged','clean','lost_fact','reworded_fact','changed_ref','held','wrong_path',
    'wrong_row','new_scope','extra_same_target','wrong_kind','remove','duplicate','new_unrelated','no_rights',
    'unrelated_lost','unrelated_changed','held_unrelated_revived','new_held_conflict'])
def test_replan_never_silently_loses_fact_or_expands_permissions(case,fault):
    if fault in ('unrelated_lost','unrelated_changed','held_unrelated_revived'):
        other=finding('different independent fact',U,None,refs=(4,))
        if fault=='held_unrelated_revived': other=hold_issue(other,'hold')
        case.old.issues.append(other)
    s=scope(case);assert s is not None
    fresh=rerouted(case)
    if fault=='unchanged': fresh=case.old
    elif fault=='clean': fresh=verdict()
    elif fault=='lost_fact': fresh.issues.pop()
    elif fault=='reworded_fact': fresh.issues[0].description+=' paraphrase'
    elif fault=='changed_ref': fresh.issues[0].source_indices=[188]
    elif fault=='held': fresh.issues[0]=hold_issue(fresh.issues[0],'hold')
    elif fault=='wrong_path': fresh.issues[0].targets[0].path=U;fresh.issues[0].targets[0].local_key=None
    elif fault=='wrong_row': fresh.issues[0].targets[0].local_key='other'
    elif fault=='new_scope': fresh.issues[0].targets.append(type(fresh.issues[0].targets[0]).model_validate(target((U,None,'upsert'))))
    elif fault=='extra_same_target': fresh.issues.append(finding('different claim',S,K,kind='classification'))
    elif fault=='wrong_kind': fresh.issues[0].kind='classification'
    elif fault=='remove': fresh.issues[0].targets[0].action='remove'
    elif fault=='duplicate': fresh.issues.append(fresh.issues[0].model_copy(deep=True))
    elif fault=='new_unrelated': fresh.issues.append(finding('new unrelated issue',U,None,refs=(4,)))
    elif fault=='new_held_conflict': fresh.issues.append(hold_issue(finding('different claim',S,K,kind='classification'),'hold'))
    elif fault=='no_rights': fresh.issues[0].targets=[];fresh.issues[1].targets=[]
    elif fault=='unrelated_lost': fresh.issues.pop()
    elif fault=='unrelated_changed': fresh.issues[-1].description+=' changed'
    elif fault=='held_unrelated_revived': fresh.issues[-1]=finding('different independent fact',U,None,refs=(4,))
    assert not verified_replan(case.old,plan(case,case.old),fresh,plan(case,fresh),s)


def test_unrelated_verified_and_held_issues_are_preserved(case):
    case.old.issues += [finding('unrelated independent fact',U,None,refs=(4,)),
                        hold_issue(finding('uncertain fact',U,None,refs=(5,)),'hold')]
    s=scope(case);fresh=rerouted(case)
    assert verified_replan(case.old,plan(case,case.old),fresh,plan(case,fresh),s)
    assert fresh.issues[-2:]==case.old.issues[-2:]


# These tests exercise the actual coordinator. Model calls are replaced; the
# actual repair-plan and scope functions still run. They are not API results.
@pytest.mark.parametrize('scenario', ['success','clean_replan','same_replan','missing_fact','review_error',
    'budget_one','budget_two','budget_consumed','repeat_after_replan','recheck_regression','unrelated_bad',
    'legacy','no_field_audit','no_independent'])
def test_coordinator_replans_only_from_accepted_candidate(case,scenario,monkeypatch):
    import extraction.semantic_coordinator as co
    from core.model_runtime import ModelError
    from extraction.structured_contracts import StructuredPatch
    base=NS(cells={'nonempty':True},initial_input_status='accepted')
    old_draft=case.draft
    bad_draft=old_draft.model_copy(deep=True)
    next(f for f in bad_draft.fields if (f.path,f.local_key)==STALE[:2]).value=['wrong addition']
    good_draft=old_draft.model_copy(deep=True)
    next(f for f in good_draft.fields if (f.path,f.local_key)==DEST[:2]).value='correctly rerouted'
    baseline=NS(state=case.state,tag='baseline'); bad_candidate=NS(state=case.state,tag='rejected');good_candidate=NS(state=case.state,tag='good')
    requests=[]; events=[]; reviewers=[]; reviews=[]
    budget=NS(remaining=2 if scenario=='budget_one' else 3 if scenario=='budget_two' else 5,
              review_remaining=0,final_completion_repair_used=False)
    rejected=verdict(case.bad[0][0]); fresh=rerouted(case)
    if scenario=='clean_replan': fresh=verdict()
    elif scenario=='same_replan': fresh=case.old
    elif scenario=='missing_fact': fresh.issues.pop()
    if scenario=='unrelated_bad': rejected=verdict(finding('unsupported',kind='unsupported'))
    case.template.export=lambda state:{}
    class Reviewer:
        def __init__(self,*args):
            self.scoped=scenario!='legacy';self.field_audit_required=scenario!='no_field_audit'
            self.segments=['source']*275;self.window='source';self.ledger=['accepted']
            self.completion_auditor=NS(allow_form_completion=False)
            self.explicit_links={};reviewers.append(self)
        def review(self,c,d):
            assert c is baseline and d is old_draft
            return case.old
        def full_review(self,c,d,changes=(),previous_issues=(),*,final=False,repair_replan=None):
            assert c is baseline and d is old_draft and not changes and final
            assert self is not reviewers[0] and self.ledger==['accepted']
            assert previous_issues==case.old.issues and repair_replan['rejected_targets']==[target(STALE)]
            reviews.append('fresh')
            if scenario=='review_error': raise ModelError('test',kind='candidate_validation')
            if scenario=='budget_consumed': budget.remaining=0
            self.ledger=['fresh']
            return fresh
        def recheck(self,c,d,changes,issues,**kwargs):
            assert kwargs['previous_draft'] is old_draft and kwargs['previous_state'] is baseline.state
            self.ledger=['rejected'] if d is bad_draft else ['final']
            reviews.append(c.tag)
            if d is bad_draft: return rejected
            if scenario=='recheck_regression': return verdict(finding('new regression',S,K,kind='regression'))
            return verdict()
        def reconcile_prior_classification(self,v,*args): return v
    def run_model(fn,request,schema,stage,*,check,**kwargs):
        requests.append(deepcopy(request));assert stage=='structured_correct'
        # First candidate is the historical wrong field. All ordinary retries
        # repeat it, and the repeat-after-replan case tests the duplicate guard.
        use_bad=len(requests)==1 or scenario in ('repeat_after_replan','unrelated_bad','legacy','no_field_audit','no_independent')
        assert not check('bad' if use_bad else 'good')
    def validate(raw,**kwargs):
        return NS(errors=[],candidate=bad_candidate if raw=='bad' else good_candidate,
                  draft=bad_draft if raw=='bad' else good_draft,patch=StructuredPatch())
    def changes(a,b):
        assert a is old_draft
        return [dict(path=P,local_key=None)] if b is bad_draft else [dict(path=S,local_key=K)]
    def change_errors(v,checked,c,*args,**kwargs):
        return [(i,{(x['path'],x['local_key']) for x in c}) for i in checked.issues]
    def request(payload,revision,p,v,d,state,t,segments,**kwargs):
        assert d is old_draft
        return dict(repair_targets=sorted(p.allowed,key=repr), feedback=kwargs['rejected_feedback'])
    monkeypatch.setattr(co,'SemanticReviewer',Reviewer)
    monkeypatch.setattr(co,'run_model_stage',run_model)
    monkeypatch.setattr(co,'validate_semantic_correction',validate)
    monkeypatch.setattr(co,'correction_request',request)
    monkeypatch.setattr(co,'actual_changes',changes)
    monkeypatch.setattr(co,'new_change_errors',change_errors)
    monkeypatch.setattr(co,'salvage_semantic_patch',lambda *a,**k:None)
    monkeypatch.setattr(co,'verified_final_completion_gaps',lambda *a:False)
    processor=NS(model=NS(supports_independent_semantic_recovery=scenario!='no_independent',structured_correct=None),
                 template=case.template,fields={})
    result,notes=co.review_and_repair(processor,base,old_draft,baseline,NS(text='source'),0,6,{},budget,
                                    lambda e,d:events.append((e,d)))
    assert budget.remaining>=0
    names=[e for e,d in events]
    if scenario in ('success','budget_two'):
        assert result is good_candidate and not notes
        assert [r['repair_targets'] for r in requests]==[[STALE],[DEST]]
        assert requests[-1]['feedback'] is None
        assert reviews==['rejected','fresh','good']
        assert names.count('structured_semantic_replan_accepted')==1
        assert names.count('structured_initial_semantic_patch')==1
        assert budget.remaining==(2 if scenario=='success' else 0)
    else:
        assert result is baseline and notes
        assert 'structured_initial_semantic_patch' not in names
        if scenario in ('clean_replan','same_replan','missing_fact','review_error','budget_consumed'):
            assert len(requests)==1 and len(reviewers)==2
            assert 'structured_semantic_replan_rejected' in names
        elif scenario=='budget_one': assert len(requests)==1 and len(reviewers)==1
        elif scenario in ('repeat_after_replan','recheck_regression'):
            assert names.count('structured_semantic_replan_accepted')==1
        else: assert 'structured_semantic_replan_started' not in names


# Full project replay: stop exactly at the first NEW model request. No invented
# continuation of the historical JSONL. Existing Stage 3-1/3-2 fixtures remain.
def test_full_recorded_fix02_reaches_new_baseline_review_without_stale_retry():
    from hashlib import sha256
    from core.model_runtime import RecoveryBudget
    from core.planning_schema import ProjectState, Template, LABELS, SYSTEM_OWNED_PATHS
    from extraction.structured_initial import ingest_initial
    from tests.test_v4_stage01_assessment_locations import RecordedInitial, UnrecordedRequest
    raw=json.loads((ROOT/'tests/fixtures/semantic_replan_fix02.json').read_text(encoding='utf8'))
    assert sha256(raw['source_text'].encode()).hexdigest()==raw['source_sha256']
    t=Template(ROOT/'templates/planning-template.json')
    base=ProjectState(initial_input_status='accepted',initial_document_id='DOC-000001',
        initial_document_digest=raw['source_sha256'],initial_template_version='1.0',
        initial_registered_at=raw['registered_at'],initial_analysis_status='pending')
    snapshot=base.model_copy(deep=True)
    model=RecordedInitial(raw);events=[]
    fields={p:dict(type=k,label=LABELS[p]) for p,k in t.fields.items() if p not in SYSTEM_OWNED_PATHS}
    with pytest.raises(UnrecordedRequest,match='^coverage$'):
        ingest_initial(NS(model=model,template=t,fields=fields),base,raw['source_text'],raw['source_name'],
                       budget=RecoveryBudget(),trace=lambda e,d:events.append((e,d)))
    assert not model.pending and base==snapshot
    assert model.calls==['extract_core','extract_dependent']+[r['phase'] for r in raw['replies']]+['coverage']
    req=model.requests[-1]
    assert req['verification_kind']=='final' and req['previous_changes']==[]
    assert req['repair_replan']['rejected_targets']==[target(STALE)]
    assert req['repair_replan']['read_only_alternatives']==[target(DEST)]
    assert req['candidate_json']['policies']['open_considerations']==['활성 기술자 목록의 제공 방법은 미정이다.']
    assert len([p for p in model.requests if p.get('repair_kind')=='semantic'])==2
    assert any(e=='structured_semantic_replan_started' for e,d in events)
    assert not any(e=='structured_initial_accepted' for e,d in events)


# Use the actual template, State inspection, field-level correction validator,
# and new-change detector, with the recorded rejected patch and synthetic reroute.
def test_real_validator_accepts_only_rerouted_leaf_and_preserves_baseline():
    from core.planning_logic import Source, review_segments
    from core.planning_schema import ProjectState, Template, validate_state
    from extraction.structured_candidate import inspect_candidate
    from extraction.structured_contracts import StructuredPatch, StructuredField
    from extraction.semantic_correction import actual_changes
    from extraction.semantic_validator import validate_semantic_correction, new_change_errors
    raw=json.loads((ROOT/'tests/fixtures/semantic_replan_fix02.json').read_text(encoding='utf8'))
    source=Source(raw['source_text']);segments=review_segments(source.text)
    assert len(segments)==275
    t=Template(ROOT/'templates/planning-template.json');base=ProjectState()
    keys={STALE[:2],DEST[:2],('data_rules.fields.name',K)}
    draft=StructuredDraft.model_validate({'fields':[f for f in raw['initial']['fields'] if (f['path'],f['local_key']) in keys]})
    accepted,report=inspect_candidate(t,base,draft,source,0,len(source.text))
    assert not report.problems,report.issues
    draft=report.normalized; state_before=accepted.state.model_copy(deep=True); base_before=base.model_copy(deep=True)
    old=StructuredVerdict.model_validate(raw['prior_verdict'])
    previous_plan=build_correction_plan(old,t,len(segments),draft,accepted.state,scoped=True)
    def validate(p,v,repair_plan,rev):
        return validate_semantic_correction(p,template=t,base=base,draft=draft,previous_state=accepted.state,
            verdict=v,plan=repair_plan,source=source,start=0,end=len(source.text),segments=segments,scoped=True,
            field_audit_required=True,revision=rev,trace=None)
    wrong=validate(StructuredPatch.model_validate(raw['rejected_patch']),old,previous_plan,1)
    assert not wrong.errors,wrong.errors
    checked=verdict(hold_issue(SemanticIssue.model_validate(raw['classification']),'insufficient independent proof'))
    changes=actual_changes(draft,wrong.draft)
    bad=new_change_errors(old,checked,changes,t,draft,wrong.draft,segments=segments,strict=True)
    s=classification_replan_scope(old,previous_plan,bad,changes,draft,t,len(segments))
    assert s is not None and s.stale=={STALE} and s.alternatives=={DEST}
    fresh=rerouted(NS(old=old));new_plan=build_correction_plan(fresh,t,len(segments),draft,accepted.state,scoped=True)
    assert verified_replan(old,previous_plan,fresh,new_plan,s)
    assert validate(StructuredPatch.model_validate(raw['rejected_patch']),fresh,new_plan,2).errors
    # Counterfactual correct patch, not a recorded model reply. Keep the exact
    # existing source text and cite both the original and the new source unit.
    f=next(f for f in draft.fields if (f.path,f.local_key)==DEST[:2])
    updated=f.model_copy(deep=True)
    updated.value=f.value+'\n시설 목록은 시설운영팀이 사전에 등록한다.'
    updated.quotes=[*f.quotes,segments[177]]
    result=validate(StructuredPatch(upsert=[updated]),fresh,new_plan,2)
    assert not result.errors,result.errors
    assert [(c['path'],c['local_key']) for c in actual_changes(draft,result.draft)]==[DEST[:2]]
    assert next(x for x in draft.fields if (x.path,x.local_key)==STALE[:2])==next(x for x in result.draft.fields if (x.path,x.local_key)==STALE[:2])
    assert accepted.state==state_before and base==base_before
    validate_state(t,result.candidate.state)
