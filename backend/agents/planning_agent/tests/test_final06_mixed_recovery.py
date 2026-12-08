"""Replay FINAL06 decoded responses. No network or case-specific production code."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json

import pytest

from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState, Template
from extraction.completion_coverage import CompletionInventory, CompletionCoverageReview, condition_records
from extraction.semantic_correction import actual_changes
from extraction.semantic_reviewer import (REVIEW_SCHEMAS, SemanticReviewer, accuracy_errors,
    merge_accuracy_retry, pending_accuracy_indices)
from extraction.semantic_validator import field_audit_errors, new_change_errors
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import AccuracyVerdict, StructuredDraft, StructuredPatch
from extraction.structured_initial import ingest_initial
from providers.gpt.adapter import GPTExtractor
from providers.claude.adapter import ClaudeExtractor
from providers.gemini.adapter import GeminiExtractor
from providers.gpt.contract_guidance import guide_request

ROOT = Path(__file__).resolve().parents[1]
C = 'release_scope.features.done_criteria'
P = 'policies.open_considerations'


@pytest.fixture(scope='module')
def case():
    fixtures = ROOT / 'tests/fixtures'
    f = json.loads((fixtures/'gpt_final06_mixed_recovery_replay.json').read_text(encoding='utf8'))
    text = json.loads((fixtures/'gpt_mixed_progress_v7_replay.json').read_text(encoding='utf8'))['source']
    assert sha256(text.encode()).hexdigest() == f['source_sha256']
    groups = {}
    facts = [r for r in f['completion']['facts'] if r['fact_id'].startswith('S')]
    for fact in facts:
        groups.setdefault(fact['source_ref'], []).append({k:v for k,v in fact.items() if k not in ('source_ref','fact_id')})
    inv = CompletionInventory(segments=[{'source_ref':i,'facts':rows} for i,rows in sorted(groups.items())])
    assert condition_records(inv) == facts
    t = Template(ROOT/'templates/planning-template.json')
    return SimpleNamespace(f=f,text=text,t=t,inventory=inv,segments=review_segments(text))


class Replay:
    supports_partitioned_initial = True
    supports_scoped_semantic_review = True
    supports_field_semantic_audit = True
    supports_completion_coverage = True
    supports_completion_binding_audit = False

    def __init__(self, case, *, separate=True):
        self.x = case
        self.pending = list(case.f['replies'])
        self.supports_separate_review_recovery = separate
        self.calls = []
        self.followup = None
        self.accuracy_retry = None

    def pop(self, stage, schema):
        self.calls.append(stage)
        assert self.pending and self.pending[0]['stage'] == stage
        response = self.pending.pop(0)['response']
        return schema.model_validate(response) if schema else self.x.inventory.model_copy(deep=True)

    def structured_extract(self, p):
        self.calls.append('extract_'+p['extraction_part'])
        return StructuredDraft.model_validate({'fields':[f for f in self.x.f['initial']['fields'] if f['path'] in p['fields']]})

    def structured_review(self, p):
        phase = p['review_phase']
        if phase == 'accuracy' and p.get('recovery_feedback'):
            self.accuracy_retry = deepcopy(p)
        return self.pop(phase, REVIEW_SCHEMAS[phase])

    def structured_correct(self, p):
        if not self.pending or self.pending[0]['stage'] != 'correct':
            # The remaining historical recheck concerns a DIFFERENT candidate.
            # Do not feed it into this new path or invent a successful reply.
            self.followup = deepcopy(p)
            self.calls.append('unrecorded_followup')
            raise ModelError('recording ends before follow-up correction',kind='request_rejected')
        return self.pop('correct', StructuredPatch)

    def completion_inventory(self, p):
        return self.pop('inventory', None)

    def review_completion_coverage(self, p):
        return self.pop('completion', CompletionCoverageReview)


def run(x, model):
    budget, events = RecoveryBudget(), []
    result = ingest_initial(SimpleNamespace(model=model,template=x.t,fields=x.t.fields), ProjectState(),x.text,
                            'equipment.txt',budget=budget,trace=lambda e,d:events.append((e,d)))
    return result,budget,events


@pytest.fixture(scope='module')
def observed(case):
    model = Replay(case)
    captures = []
    def observe(previous, checked, changes, template, before, after, **kwargs):
        bad = new_change_errors(previous,checked,changes,template,before,after,**kwargs)
        captures.append((previous,checked,changes,before,after,bad))
        return bad
    with patch('extraction.semantic_coordinator.new_change_errors',side_effect=observe):
        result,budget,events = run(case,model)
    return SimpleNamespace(result=result,budget=budget,events=events,model=model,captures=captures)


def test_reproduce_old_final06_on_identical_recorded_responses(case):
    model = Replay(case,separate=False)
    with patch('extraction.semantic_validator._independent_mixed_completion_progress',return_value=False):
        result,budget,events = run(case,model)
    assert not model.pending and len(model.calls)==13
    assert case.t.export(result.state)==case.f['old_final']
    assert budget.remaining==0 and result.review_blocked
    assert len(result.reviews)==30


def test_preserve_all_fourteen_verified_changes_and_repair_only_remaining_scope(case,observed):
    r=observed
    assert len(r.captures)==1
    previous,checked,changes,before,after,bad=r.captures[0]
    assert changes==case.f['changes'] and len(changes)==14
    assert len(previous.issues)==63 and len(checked.issues)==2 and not bad
    assert r.model.calls[-1]=='unrecorded_followup' and r.model.pending[0]['stage']=='recheck'
    assert r.budget.remaining==3 and r.budget.review_remaining==0
    assert r.model.accuracy_retry['retry_field_indices']==[109]
    assert r.model.followup['repair_targets']==[{'path':C,'local_key':'예약 반려','action':'upsert','source_indices':[88]}]
    doc=case.t.export(r.result.state)
    assert {f['name']:len(f['done_criteria']) for f in doc['release_scope']['features']}=={
        '장비 예약 신청':13,'예약 신청 취소':5,'예약 승인':9,'예약 반려':8,'예약 내역 조회':5}
    assert r.result.review_blocked and not r.result.source_review_verified
    assert Source(case.text).digest not in r.result.state.documents
    assert not any(e=='structured_initial_accepted' for e,d in r.events)
    for f in doc['release_scope']['features']:
        old=next(x for x in case.f['old_final']['release_scope']['features'] if x['name']==f['name'])
        assert f['done_criteria'][:len(old['done_criteria'])]==old['done_criteria']


@pytest.mark.parametrize('fault',['stale','deleted_policy','replaced_policy','missing_quote','unrelated_scalar','held_cross_target','no_proof','new_regression'])
def test_partial_acceptance_does_not_waive_real_damage(case,observed,fault):
    previous,checked,_,before,after,_=observed.captures[0]
    previous=previous.model_copy(deep=True);checked=checked.model_copy(deep=True);after=after.model_copy(deep=True)
    policy=next(f for f in after.fields if f.path==P)
    if fault=='stale': policy.value.append('원문과 다른 값')
    elif fault=='deleted_policy': policy.value.pop(0)
    elif fault=='replaced_policy': policy.value[0]='다른 값'
    elif fault=='missing_quote': policy.quotes.pop(0)
    elif fault=='unrelated_scalar': next(f for f in after.fields if f.path=='overview.summary').value='다른 요약'
    elif fault=='held_cross_target':
        held=next(i for i in previous.issues if i._held_targets and i._held_targets[0].path==P)
        held._held_targets=(*held._held_targets,previous.issues[-1].targets[0])
    elif fault=='no_proof': checked._completion_progress_proof=None
    elif fault=='new_regression':
        issue=checked.issues[-1].model_copy(deep=True);issue.kind='regression';checked.issues.append(issue)
    assert new_change_errors(previous,checked,actual_changes(before,after),case.t,before,after,segments=case.segments,strict=True)


@pytest.fixture(scope='module')
def accuracy_case(case):
    draft=StructuredDraft.model_validate(case.f['initial'])
    candidate,report=inspect_candidate(case.t,ProjectState(),draft,Source(case.text),0,len(case.text))
    assert not report.issues
    draft=report.normalized
    prior=AccuracyVerdict.model_validate(case.f['replies'][1]['response'])
    coverage=REVIEW_SCHEMAS['coverage'].model_validate(case.f['replies'][0]['response'])
    reviewer=SemanticReviewer(Replay(case),case.t,case.t.fields,case.text,0,{'previous_context':'','identities':{}},RecoveryBudget(),None)
    request=reviewer.scoped_request(candidate,draft)
    def check(v):
        return accuracy_errors(v,coverage,case.text,case.t,draft,candidate.state)+field_audit_errors(v,draft,case.t,candidate.state)
    assert pending_accuracy_indices(prior,check)==[109]
    return SimpleNamespace(prior=prior,request=request,check=check)


def test_actual_missing_index_can_be_restored_without_replacing_prior_findings(accuracy_case):
    a=accuracy_case
    reply=AccuracyVerdict(valid=True,issues=[],missing_checks=[],field_audit={'supported':[109],'problems':[],'uncertain':[]})
    merged=merge_accuracy_retry(a.prior,reply,[109],a.request)
    assert not a.check(merged)
    assert merged.issues==a.prior.issues and merged.missing_checks==a.prior.missing_checks
    assert 109 not in a.prior.field_audit.supported
    assert merged.field_audit.supported[-1]==109


@pytest.mark.parametrize('fault',['wrong_index','duplicate','conflicting_missing','unmapped_issue','invalid_validity','bad_problem_ref'])
def test_accuracy_partial_merge_fails_closed(accuracy_case,fault):
    a=accuracy_case
    v=AccuracyVerdict(valid=True,issues=[],missing_checks=[],field_audit={'supported':[109],'problems':[],'uncertain':[]})
    if fault=='wrong_index':v.field_audit.supported=[108]
    elif fault=='duplicate':v.field_audit.supported=[109,109]
    elif fault=='conflicting_missing':v.missing_checks=[a.prior.missing_checks[0].model_copy(update={'reason':'다른 판정'})]
    elif fault=='unmapped_issue':v.issues=[a.prior.issues[0]];v.valid=False
    elif fault=='invalid_validity':v.valid=False
    elif fault=='bad_problem_ref':v.field_audit.supported=[];v.field_audit.problems=[{'field_index':109,'issue_indices':[99]}];v=AccuracyVerdict.model_validate(v.model_dump())
    assert merge_accuracy_retry(a.prior,v,[109],a.request) is v


def test_full_retry_is_not_overwritten(case,accuracy_case):
    a=accuracy_case
    v=AccuracyVerdict.model_validate(case.f['replies'][2]['response'])
    assert merge_accuracy_retry(a.prior,v,[109],a.request) is v
    assert not a.check(v)


def test_budget_separation_is_bounded_and_opt_in():
    assert GPTExtractor.supports_separate_review_recovery is True
    assert not getattr(ClaudeExtractor,'supports_separate_review_recovery',False)
    assert not getattr(GeminiExtractor,'supports_separate_review_recovery',False)
    assert RecoveryBudget(remaining=0).review_remaining == 0
    budget=RecoveryBudget(remaining=2)
    attempts=[]
    def invalid(p):
        attempts.append(p)
        return AccuracyVerdict(valid=True,issues=[],missing_checks=[])
    with pytest.raises(ModelError):
        run_model_stage(invalid,{},AccuracyVerdict,'structured_review_accuracy',budget=budget,review_recovery=True,
                        check=lambda _:['failure'+str(len(attempts))])
    assert len(attempts)==4 and budget.review_remaining==0 and budget.remaining==2
    with pytest.raises(ModelError):
        run_model_stage(invalid,{},AccuracyVerdict,'structured_review_accuracy',budget=budget,review_recovery=True,
                        check=lambda _:['failure'])
    assert len(attempts)==5 and budget.remaining==2
    with pytest.raises(ModelError):
        run_model_stage(invalid,{},AccuracyVerdict,'structured_correct',budget=budget,
                        check=lambda _:['failure'+str(len(attempts))])
    assert budget.remaining==0 and len(attempts)==8


def test_scoped_retry_wire_instructions_do_not_change_normal_contract():
    normal={'review_phase':'accuracy','verification_kind':'initial'}
    scoped=dict(normal,retry_field_indices=[109])
    _,task=guide_request(normal,'normal task','AccuracyVerdict',review=True)
    assert 'retry_field_indices' not in task
    _,task=guide_request(scoped,'normal task','AccuracyVerdict',review=True)
    assert 'retry_field_indices' in task and '전체 정확성 검토' in task
