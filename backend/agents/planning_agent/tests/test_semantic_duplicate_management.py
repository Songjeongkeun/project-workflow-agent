# 독립 오류 검토 결과와 교정 범위를 검사하며 실제 FIX02 기록은 보존하고 이후 응답은 모의 처리한다.
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from extraction.semantic_correction import (
    build_correction_plan, correction_request, shared_missing_repair_groups,
)
from extraction.semantic_reviewer import combine_reviews, coverage_ledger, REVIEW_PROMPTS
from extraction.structured_contracts import (
    AccuracyVerdict, CoverageVerdict, SemanticIssue, StructuredDraft, StructuredVerdict,
    hold_issue, issue_id, issue_records,
)

ROOT = Path(__file__).resolve().parents[1]
P = 'policies.open_considerations'
S = 'data_rules.fields.source'
C = 'release_scope.features.done_criteria'
L = 'data_rules.fields.related_features'
N = 'data_rules.fields.name'


def issue(description='first distinct fact', *, path=P, key=None, refs=(177,), kind='missing', action='upsert'):
    return SemanticIssue.model_validate(dict(kind=kind, description=description,
        source_indices=list(refs), targets=[dict(path=path, local_key=key, action=action)]))


def field(path=P, key=None, value=None):
    return dict(path=path, local_key=key, value=['existing fact'] if value is None else value,
        quotes=['existing fact'], feature_keys=[])


def group_case(issues, fields=None, *, allowed=None, kinds=None):
    fields = fields if fields is not None else [field()]
    draft = StructuredDraft.model_validate({'fields':fields})
    template = NS(fields=kinds or {P:'list', S:'text', C:'list', L:'list', N:'text'}, rows={
        'data_rules.fields':{}, 'release_scope.features':{}}, export=lambda state: {'unchanged': True})
    state = NS(cells={}, rows={}, public_ids={})
    allowed = set(allowed) if allowed is not None else {(t.path,t.local_key,t.action) for i in issues for t in i.targets}
    return draft, template, state, allowed


def groups(issues, fields=None, *, allowed=None, kinds=None, count=275):
    draft, template, _, allowed = group_case(issues, fields, allowed=allowed, kinds=kinds)
    return shared_missing_repair_groups(issues, allowed, template, draft, count)


@pytest.fixture
def recorded():
    f = json.loads((ROOT/'tests/fixtures/semantic_duplicate_fix02.json').read_text(encoding='utf8'))
    coverage = CoverageVerdict.model_validate({'valid':False, 'issues':[f['coverage_issue']], 'coverage':[f['coverage_fact']]})
    accuracy = AccuracyVerdict.model_validate({'valid':False, 'issues':[f['accuracy_issue']], 'missing_checks':[f['missing_check']]})
    assert issue_id(coverage.issues[0]) == f['missing_check']['issue_id']
    return f, coverage, accuracy


def test_recorded_paraphrases_remain_independent_but_share_one_scope(recorded):
    f, coverage, accuracy = recorded
    before = (coverage.model_copy(deep=True), accuracy.model_copy(deep=True))
    verdict = combine_reviews(coverage, accuracy)
    assert verdict.model_dump(mode='json') == f['combined']
    ids = [issue_id(i) for i in verdict.issues]
    assert len(set(ids)) == 2
    assert groups(verdict.issues) == [dict(path=P, local_key=None, action='upsert', source_indices=[177], issue_ids=ids)]
    assert (coverage, accuracy) == before
    ledger = coverage_ledger(coverage)
    assert ledger[0]['issue_ids'] == [ids[0]] and ledger[1]['issue_ids'] == []
    assert not verdict.valid


def test_exact_id_reuse_preserves_accuracy_index_and_combines_to_one(recorded):
    _, coverage, accuracy = recorded
    # Construct the response instructed by the new prompt, not a new live model receipt.
    accurate = accuracy.model_copy(deep=True)
    accurate.issues = [coverage.issues[0].model_copy(deep=True)]
    accurate.field_audit = type(accurate).model_validate({'valid':False,'issues':[accurate.issues[0].model_dump()],
        'missing_checks':[accurate.missing_checks[0].model_dump()],
        'field_audit':{'supported':[], 'problems':[{'field_index':8,'issue_indices':[0]}], 'uncertain':[]}}).field_audit
    merged = combine_reviews(coverage, accurate)
    assert len(merged.issues) == 1 and issue_id(merged.issues[0]) == issue_id(coverage.issues[0])
    assert accurate.field_audit.problems[0].issue_indices == [0]
    assert not merged.valid and groups(merged.issues) == []
    assert 'confirmed' in REVIEW_PROMPTS['accuracy'] and '그대로 복사' in REVIEW_PROMPTS['accuracy']


@pytest.mark.parametrize('status, unproven', [('uncertain',False),('represented',True)])
def test_repeated_held_id_never_regains_permission(recorded, status, unproven):
    _, coverage, accuracy = recorded
    accurate = accuracy.model_copy(deep=True)
    accurate.issues = [coverage.issues[0].model_copy(deep=True)]
    accurate.missing_checks[0].status = status
    held = combine_reviews(coverage, accurate, unproven_represented={issue_id(coverage.issues[0])} if unproven else ())
    assert len(held.issues) == 1 and not held.issues[0].targets and not held.valid
    assert groups([held.issues[0], issue('different fact')]) == []


def test_distinct_facts_same_scope_are_not_merged():
    facts = [issue('관리자는 24시간 안에 확인한다.'), issue('직원은 7일 안에 취소한다.')]
    before = deepcopy(facts)
    result = groups(facts)
    assert len(result) == 1 and result[0]['issue_ids'] == [issue_id(i) for i in facts]
    assert len(issue_records(facts)) == 2 and facts == before
    assert facts[0].description != facts[1].description


@pytest.mark.parametrize('variant', [
    'different_source','partial_source_overlap','different_path','different_row','remove','classification',
    'relation','unsupported','empty_refs','invalid_ref','negative_ref','not_allowed','held','same_id',
    'empty_field','new_field','completion','link','identity','scalar','bool','multi_target',
    'completion_gap','completion_fact','grounded_identity','pending_overlap','unknown_field','held_same_id',
])
def test_grouping_exclusions(variant):
    a,b = issue('A'), issue('B')
    fs = [field()]
    kw = {}
    if variant == 'different_source': b.source_indices = [178]
    elif variant == 'partial_source_overlap': b.source_indices = [177,178]
    elif variant == 'different_path': b = issue('B',path=S,key='x');fs.append(field(S,'x','known'))
    elif variant == 'different_row': a=issue('A',path=S,key='x');b=issue('B',path=S,key='y');fs=[field(S,'x','known'),field(S,'y','known')]
    elif variant == 'remove': b.targets[0].action = 'remove'
    elif variant in ('classification','relation','unsupported'): b.kind = variant
    elif variant == 'empty_refs': b.source_indices = []
    elif variant == 'invalid_ref': a.source_indices=b.source_indices=[275]
    elif variant == 'negative_ref': a.source_indices=b.source_indices=[-1]
    elif variant == 'not_allowed': kw['allowed'] = set()
    elif variant == 'held': b=hold_issue(b,'uncertain')
    elif variant == 'same_id': b=a.model_copy(deep=True)
    elif variant == 'empty_field': fs=[field(value=[])]
    elif variant == 'new_field': fs=[]
    elif variant == 'completion': a=issue('A',path=C,key='x');b=issue('B',path=C,key='x');fs=[field(C,'x',['known'])]
    elif variant == 'link': a=issue('A',path=L,key='x');b=issue('B',path=L,key='x');fs=[field(L,'x',['known'])]
    elif variant == 'identity': a=issue('A',path=N,key='x');b=issue('B',path=N,key='x');fs=[field(N,'x','known')]
    elif variant in ('scalar','bool'): kw['kinds']={P:'text' if variant=='scalar' else 'bool'};fs=[field(value='known' if variant=='scalar' else True)]
    elif variant == 'multi_target': b.targets.append(issue(path=S,key='x').targets[0])
    elif variant == 'completion_gap': b._completion_gap=True
    elif variant == 'completion_fact': b._completion_fact={'fact':'x'}
    elif variant == 'grounded_identity': b._grounded_identity_targets=((N,'x'),)
    elif variant == 'pending_overlap': b._pending_completion_overlap=('SI-x',)
    elif variant == 'unknown_field': kw['kinds']={S:'text'}
    elif variant == 'held_same_id': return assert_held_same_id(a,b)
    assert groups([a,b],fs,**kw) == []


def assert_held_same_id(a,b):
    assert groups([a,b,hold_issue(b,'hold wins')]) == []


@pytest.mark.parametrize('path,key,value,kind', [(P,None,['existing'],'list'),(S,'x','existing','text')])
def test_equivalent_reference_order_groups_without_rewriting_refs(path,key,value,kind):
    a=issue('A',path=path,key=key,refs=(178,177,177));b=issue('B',path=path,key=key,refs=(177,178))
    result=groups([a,b],[field(path,key,value)],kinds={path:kind})
    assert result[0]['source_indices']==[177,178]
    assert a.source_indices==[178,177,177] and b.source_indices==[177,178]


@pytest.mark.parametrize('scoped,audit,has_group', [(True,True,True),(True,False,False),(False,False,False)])
def test_correction_request_adds_only_read_only_metadata(recorded,scoped,audit,has_group):
    _, coverage, accuracy = recorded
    verdict=combine_reviews(coverage,accuracy)
    draft,t,state,allowed=group_case(verdict.issues)
    plan=build_correction_plan(verdict,t,275,draft,state,scoped=scoped)
    old=(verdict.model_copy(deep=True),draft.model_copy(deep=True),plan)
    rejected={'reason':'previous rejection','issues':['record retained']}
    r=correction_request({'source_segments':['x']},1,plan,verdict,draft,state,t,['x']*275,
        scoped=scoped,field_audit_required=audit,rejected_feedback=rejected)
    assert ('shared_missing_repair_groups' in r)==has_group
    assert ('shared_missing_repair_guidance' in r)==has_group
    assert {(x['path'],x['local_key'],x['action']) for x in r['repair_targets']}==allowed==plan.allowed
    if scoped:
        assert r['correction_feedback']==issue_records(verdict.issues)
        assert r['repair_targets'][0]['source_indices']==[177]
        assert r['previous_rejected_correction']==rejected
    if has_group:
        assert len(r['shared_missing_repair_groups'])==1
        assert set(r['shared_missing_repair_groups'][0]['issue_ids'])=={issue_id(i) for i in verdict.issues}
        assert '새 교정 권한이 아니다' in r['shared_missing_repair_guidance']
    assert (verdict,draft,plan)==old


def test_deferred_scope_does_not_reappear_in_request(recorded):
    _, coverage, accuracy=recorded
    verdict=combine_reviews(coverage,accuracy)
    draft,t,state,_=group_case(verdict.issues)
    plan=NS(original_allowed=frozenset({(P,None,'upsert')}),allowed=frozenset())
    r=correction_request({},1,plan,verdict,draft,state,t,['x']*275,scoped=True,field_audit_required=True,rejected_feedback=None)
    assert r['repair_targets']==[] and r['correction_feedback']==[]
    assert 'shared_missing_repair_groups' not in r


def test_actual_project_template_and_candidate(recorded):
    # This integration test is intended for the real project, not the partial source harness.
    from core.planning_logic import Source, review_segments
    from core.planning_schema import ProjectState, Template, validate_state
    from extraction.structured_candidate import inspect_candidate
    from hashlib import sha256
    f,coverage,accuracy=recorded
    previous=json.loads((ROOT/'tests/fixtures/semantic_multifield_fix02.json').read_text(encoding='utf8'))
    source=Source(previous['source_text'])
    assert sha256(source.text.encode()).hexdigest()==f['source_sha256']
    segments=review_segments(source.text)
    t=Template(ROOT/'templates/planning-template.json')
    draft=StructuredDraft.model_validate({'fields':previous['original_fields']})
    trial,report=inspect_candidate(t,ProjectState(),draft,source,0,len(source.text))
    assert not report.problems,report.issues
    verdict=combine_reviews(coverage,accuracy)
    plan=build_correction_plan(verdict,t,len(segments),report.normalized,trial.state,scoped=True)
    before=trial.state.model_copy(deep=True)
    r=correction_request({},1,plan,verdict,report.normalized,trial.state,t,segments,scoped=True,field_audit_required=True,rejected_feedback=None)
    assert len(r['shared_missing_repair_groups'])==1 and len(r['correction_feedback'])==2
    assert plan.allowed==frozenset({(P,None,'upsert')})
    assert trial.state==before
    validate_state(t,trial.state)
