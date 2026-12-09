"""Regression tests for exact source anchoring; no live model requests."""
from types import SimpleNamespace

import pytest

from core.planning_schema import CoverageTarget
from core.requirement_semantics import (
    RULE_PLACEMENT_POLICY,
    EXPLICIT_COMPLETION_RULE, COMPLETION_AUDIT_RULE,
)
from extraction.completion_coverage import (
    COVERAGE_PROMPT, INVENTORY_PROMPT, CompletionCoverageReview,
    CompletionReceipt, CriterionBinding, receipt_errors, _auditor_receipt_errors,
)
from extraction.semantic_reviewer import REVIEW_PROMPTS
from extraction.semantic_validator import apply_assessments, _source_claim_matches
from extraction.structured_contracts import (
    AccuracyVerdict, IssueAuditVerdict, StructuredVerdict, issue_id,
)
from tests.test_mixed_semantic_progress_v7 import case


@pytest.fixture(scope='module')
def rejected_relation(case):
    # Actual FIX05 relation proposal; the rejected assessment is synthetic.
    issue = next(i for i in AccuracyVerdict.model_validate(case.f['accuracy'][1]).issues
                 if i.kind == 'relation' and i.targets[0].local_key == '장비 코드')
    assessment = next(a for a in IssueAuditVerdict.model_validate(case.f['adjudicate']).assessments
                      if a.issue_id == issue_id(issue))
    ref = next(n for n, s in enumerate(case.segments)
               if s == '관련 기능: 장비 예약 신청, 예약 내역 조회')
    # There are multiple identical-looking labels elsewhere: use the actual
    # data row location, rather than a hard-coded segment index.
    assert case.segments[ref] == '관련 기능: 장비 예약 신청, 예약 내역 조회'
    return SimpleNamespace(case=case, issue=issue, assessment=assessment, ref=ref)


def _result(r, *, cite=True, indices=True, mutate=None):
    a = r.assessment.model_copy(deep=True)
    a.decision = 'rejected'
    a.basis = 'explicit'
    if cite:
        a.source_claim += ' / ' + r.case.segments[r.ref]
    if indices:
        a.source_indices.append(r.ref)
    if mutate:
        mutate(a)
    return apply_assessments(IssueAuditVerdict(assessments=[a]),
        StructuredVerdict(valid=False, issues=[r.issue]), r.case.t, r.case.draft,
        r.case.candidate.state, r.case.segments)


def test_actual_relation_refutation_accepts_both_real_citations(rejected_relation):
    result = _result(rejected_relation)
    assert result.valid and not result.issues


@pytest.mark.parametrize('cite,indices', [(False, True), (True, False), (False, False)])
def test_refutation_needs_actual_target_citation_not_just_number(rejected_relation, cite, indices):
    result = _result(rejected_relation, cite=cite, indices=indices)
    assert not result.valid and len(result.issues) == 1 and not result.issues[0].targets


@pytest.mark.parametrize('mutate', [
    lambda a: setattr(a, 'locations', []),
    lambda a: setattr(a, 'locations', [CoverageTarget(path='data_rules.fields.related_features', item='R0015')]),
    lambda a: setattr(a, 'current_claim', '예약 반려'),
    lambda a: setattr(a, 'source_claim', '원문에 없는 근거'),
    lambda a: a.source_indices.append(99999),
])
def test_refutation_does_not_grant_unsupported_clearance(rejected_relation, mutate):
    result = _result(rejected_relation, mutate=mutate)
    assert not result.valid and not result.issues[0].targets


def test_multiple_target_groups_each_need_a_cited_segment():
    segments = ['기존 문제', '첫 행 근거', '둘째 행 근거', '무관한 문장']
    kwargs = dict(original_refs={0}, supporting_refs={1,2}, required_ref_groups=[{1},{2}])
    assert _source_claim_matches('기존 문제 / 첫 행 근거 / 둘째 행 근거', {0,1,2}, segments, **kwargs)
    assert not _source_claim_matches('기존 문제 / 첫 행 근거', {0,1,2}, segments, **kwargs)
    assert not _source_claim_matches('기존 문제 / 첫 행 근거 / 무관한 문장', {0,1,2,3}, segments, **kwargs)
    assert not _source_claim_matches('첫 행 근거 / 둘째 행 근거', {0,1,2}, segments, **kwargs)


def test_source_quote_in_same_segment_can_be_original_and_existing_evidence():
    assert _source_claim_matches('직원이 기록을 조회한다.', {0}, ['직원이 기록을 조회한다.'],
        original_refs={0}, required_ref_groups=[{0}])


@pytest.fixture
def completion():
    segments = ['자료를 저장한다; 결과를 표시한다; 관리자에게 알린다.']
    facts = [{'fact_id':'S0-F0', 'source_ref':0, 'claim':'저장과 표시', 'quotes':['자료를 저장한다','결과를 표시한다'],
              'feature_ids':['FEAT-001'], 'disposition':'required'}]
    active = {'FEAT-001': {'done_criteria':['자료를 저장하고 결과를 표시한다.']}}
    check = CompletionReceipt(fact_id='S0-F0', decision='covered',
        bindings=[CriterionBinding(feature_id='FEAT-001', criterion_index=0, criterion_quote=active['FEAT-001']['done_criteria'][0])],
        missing_feature_ids=[], source_quotes=['자료를 저장한다','결과를 표시한다'], reason='두 결과가 반영됨')
    return segments, facts, active, check


@pytest.mark.parametrize('quotes,valid', [
    (['자료를 저장한다','결과를 표시한다'], True),
    (['자료를 저장한다; 결과를 표시한다'], True),
    (['자료를 저장한다; 결과를 표시한다; 관리자에게 알린다.'], True),
    (['자료를 저장한다'], False),
    (['결과를 표시한다'], False),
    (['관리자에게 알린다.'], False),
    (['자료를 저장한다','관리자에게 알린다.'], False),
    (['자료를 저장한다','결과를 삭제한다'], False),
    ([], False),
])
def test_completion_receipt_source_anchors(completion, quotes, valid):
    segments, facts, active, check = completion
    check.source_quotes = quotes
    result = CompletionCoverageReview(checks=[check])
    errors = receipt_errors(result, facts, segments, active)
    assert bool(errors) != valid
    if not valid:
        assert any('source_evidence' in e or 'unanchored_fact_quote' in e for e in errors)
        assert 'completion_coverage_invalid_fact_scope:S0-F0' in _auditor_receipt_errors(result, facts, segments, active)


def test_original_claude_scope_rules_restored():
    from hashlib import sha256
    from pathlib import Path
    import core.requirement_semantics as semantics
    # The pre-GPT Claude Git revision and original GPT integration share this file.
    raw = Path(semantics.__file__).read_bytes().replace(b'\r\n', b'\n')
    assert sha256(raw).hexdigest() == 'b634ae5776fd2b0e85f311902ff23e47de952ca66b48c81fa736aaa59d52959f'
    for prompt in (RULE_PLACEMENT_POLICY, EXPLICIT_COMPLETION_RULE, COMPLETION_AUDIT_RULE,
                   INVENTORY_PROMPT, COVERAGE_PROMPT, *(REVIEW_PROMPTS[p] for p in ('accuracy','adjudicate','recheck'))):
        assert '완료 조건의 직접 귀속:' not in prompt
        assert '직접 관계 판단:' not in prompt
    assert '특정 기능에 직접 귀속된 검증 가능한 확정 조건·결과' in EXPLICIT_COMPLETION_RULE


@pytest.mark.parametrize('path,values', [
    ('release_plan.pre_launch_checks', ['저장 실패 시 기존 기록을 유지한다.', '담당자만 변경할 수 있다.']),
    ('release_scope.out_of_scope', ['자동 알림', '외부 결제']),
])
def test_compound_rejection_requires_all_exact_values_and_source(path, values):
    from pathlib import Path
    from core.planning_logic import Source, review_segments
    from core.planning_schema import Template, ProjectState
    from extraction.structured_candidate import inspect_candidate
    from extraction.structured_contracts import StructuredDraft, StructuredField, SemanticIssue, SemanticTarget
    text = '\n'.join(values)
    segments = review_segments(text)
    template = Template(Path(__file__).resolve().parents[1]/'templates/planning-template.json')
    draft = StructuredDraft(fields=[StructuredField(path=path, value=values, quotes=values)])
    candidate, report = inspect_candidate(template, ProjectState(), draft, Source(text), 0, len(text))
    assert not report.issues
    issue = SemanticIssue(kind='classification', description='검토에서 기존 목록의 일부가 없다고 판단함',
        source_indices=list(range(len(segments))), targets=[SemanticTarget(path=path, local_key=None, action='upsert')])
    original = StructuredVerdict(valid=False, issues=[issue])
    data = dict(issue_id=issue_id(issue), decision='rejected', basis='explicit',
        source_indices=list(range(len(segments))), current_claim=' / '.join(values), source_claim=' / '.join(segments),
        locations=[dict(path=path, item=None)], reason='독립 검토: 기존의 두 항목을 확인함')
    def apply(**changes):
        response = IssueAuditVerdict.model_validate({'assessments':[dict(data, **changes)]})
        return apply_assessments(response, original, template, report.normalized, candidate.state, segments)
    assert apply().valid
    assert not apply(current_claim=values[0]+' / 원문에 없는 항목').valid
    assert not apply(current_claim=values[0]+' / '+values[0]).valid
    assert not apply(source_claim='원문에 없는 근거').valid
    assert not apply(locations=[]).valid
    confirmed = apply(decision='confirmed')
    assert not confirmed.valid and not confirmed.issues[0].targets
    assert original.issues == [issue]


def test_independent_assessment_scopes_only_reference_ledger(monkeypatch):
    from copy import deepcopy
    from pathlib import Path
    from core.model_runtime import RecoveryBudget
    from core.planning_logic import Source, review_segments
    from core.planning_schema import Template, ProjectState, IDENTITIES
    from extraction.structured_candidate import inspect_candidate
    from extraction.structured_contracts import StructuredDraft, StructuredField, SemanticIssue, SemanticTarget
    from extraction.semantic_reviewer import SemanticReviewer
    path = 'release_plan.pre_launch_checks'
    values = ['입력을 검사한다.', '오류를 기록한다.']
    text = '\n'.join([*values, '웹 브라우저에서 이용한다.'])
    segments = review_segments(text)
    t = Template(Path(__file__).resolve().parents[1]/'templates/planning-template.json')
    draft = StructuredDraft(fields=[StructuredField(path=path, value=values, quotes=values)])
    candidate, report = inspect_candidate(t, ProjectState(), draft, Source(text), 0, len(text))
    assert not report.issues
    issue = SemanticIssue(kind='classification', description='목록에 조건이 누락된 것으로 판단함',
        source_indices=[0], targets=[SemanticTarget(path=path, local_key=None, action='upsert')])
    original = StructuredVerdict(valid=False, issues=[issue])
    reviewer = SemanticReviewer(SimpleNamespace(supports_scoped_semantic_review=True), t, t.fields,
        text, 0, {'previous_context':'', 'identities':IDENTITIES}, RecoveryBudget(5), None)
    request = reviewer.scoped_request(candidate, report.normalized)
    request['coverage_ledger'] = [dict(source_ref=0, targets=[]),
        dict(source_ref=1, targets=[dict(path=path,item=None)]), dict(source_ref=2, targets=[])]
    before = deepcopy(request)
    def review(phase, payload, check, **kwargs):
        assert phase == 'adjudicate'
        assert payload['coverage_ledger'] == before['coverage_ledger'][:2]
        for k,v in before.items():
            if k != 'coverage_ledger':
                assert payload[k] == v
        response = IssueAuditVerdict.model_validate({'assessments':[dict(issue_id=issue_id(issue),
            decision='rejected', basis='explicit', source_indices=[0], current_claim=values[0],
            source_claim=segments[0], locations=[dict(path=path,item=None)], reason='기존 값에 포함됨')]})
        assert not check(response)
        return response
    monkeypatch.setattr(reviewer, 'call_review', review)
    assert reviewer.adjudicate(original, [issue], request, candidate, report.normalized).valid
    assert request == before
    assert reviewer.budget.remaining == 5


@pytest.fixture
def repair_scope_case():
    """A non-reservation domain; semantic mistakes remain valid data structurally."""
    from pathlib import Path
    from core.planning_logic import Source, review_segments
    from core.planning_schema import Template, ProjectState, IDENTITIES
    from extraction.structured_candidate import inspect_candidate
    from extraction.structured_contracts import StructuredDraft, StructuredField, SemanticIssue, SemanticTarget
    text = ('교육 신청 기능을 제공한다.\n교육 취소 기능을 제공한다.\n교육 코드는 문자열이다.\n'
            '교육 코드는 교육 신청에만 사용한다.\n교육 코드는 등록된 목록에서 선택한다.\n'
            '정상 신청을 검증한다.\n담당자만 교육을 관리한다.')
    source = Source(text)
    segments = review_segments(text)
    t = Template(Path(__file__).resolve().parents[1]/'templates/planning-template.json')
    base = ProjectState()
    link = 'data_rules.fields.related_features'
    fmt = 'data_rules.fields.format_and_structure'
    origin = 'data_rules.fields.source'
    independent = 'release_plan.pre_launch_checks'
    def field(path, value, ref, key=None, links=()):
        return StructuredField(path=path, value=value, local_key=key,
                               quotes=[segments[ref]], feature_keys=list(links))
    raw = StructuredDraft(fields=[
        field('release_scope.features.name', '교육 신청', 0, 'apply'),
        field('release_scope.features.name', '교육 취소', 1, 'cancel'),
        field('data_rules.fields.name', '교육 코드', 2, 'code'),
        field(fmt, '정수', 2, 'code'),
        field(link, None, 3, 'code', links=['apply', 'cancel']),
        field(origin, '사용자 자유 입력', 4, 'code'),
    ])
    candidate, report = inspect_candidate(t, base, raw, source, 0, len(text))
    assert not report.issues, report.issues
    def issue(path, key=None, refs=(), kind='unsupported', action='upsert'):
        return SemanticIssue(kind=kind, description=f'{path}의 의미 교정 필요', source_indices=list(refs),
                             targets=[SemanticTarget(path=path, local_key=key, action=action)])
    return SimpleNamespace(t=t, base=base, candidate=candidate, draft=report.normalized, source=source,
        segments=segments, field=field, issue=issue, link=link, fmt=fmt, origin=origin, independent=independent,
        payload={'source_text':text,'previous_context':'','fields':t.fields,'identities':IDENTITIES,
                 'existing':t.export(base)})


def test_repair_preflight_excludes_only_unexecutable_positive_scope(repair_scope_case):
    from extraction.semantic_correction import build_correction_plan, correction_request
    from extraction.semantic_validator import validate_semantic_correction
    from extraction.structured_contracts import StructuredPatch
    c = repair_scope_case
    blocked = [c.issue(c.link,'code'), c.issue(c.fmt,'code')]
    valid = c.issue(c.independent, refs=[5], kind='missing')
    verdict = StructuredVerdict(valid=False, issues=[*blocked, valid])
    before = verdict.model_copy(deep=True)
    plan = build_correction_plan(verdict,c.t,len(c.segments),c.draft,c.candidate.state,scoped=True)
    assert plan.original_allowed == {(c.link,'code','upsert'),(c.fmt,'code','upsert'),(c.independent,None,'upsert')}
    assert plan.allowed == {(c.independent,None,'upsert')}
    assert len(plan.warnings) == 2 and verdict == before
    request = correction_request(c.payload,1,plan,verdict,c.draft,c.candidate.state,c.t,c.segments,
                                 scoped=True,field_audit_required=True,rejected_feedback=None)
    assert [i['issue_id'] for i in request['correction_feedback']] == [issue_id(valid)]
    assert [i['issue_id'] for i in request['repair_priorities']] == [issue_id(valid)]
    assert request['source_text'] == c.source.text
    assert request['candidate_json'] == c.t.export(c.candidate.state)
    assert request['previous_draft'] == c.draft.model_dump(mode='json')
    result = validate_semantic_correction(StructuredPatch(upsert=[
        c.field(c.link,None,3,'code',links=['apply']), c.field(c.fmt,'문자열',2,'code'),
        c.field(c.independent,['정상 신청을 검증한다.'],5)]), template=c.t,base=c.base,
        draft=c.draft,previous_state=c.candidate.state,verdict=verdict,plan=plan,source=c.source,
        start=0,end=len(c.source.text),segments=c.segments,scoped=True,field_audit_required=True,revision=1,trace=None)
    assert not result.errors, result.errors
    assert all(f in result.draft.fields for f in c.draft.fields)
    assert verdict == before  # deferred findings are not resolved by planning


def test_repair_preflight_preserves_deletion_clear_and_dependency_contracts(repair_scope_case):
    from extraction.semantic_correction import build_correction_plan, normalize_semantic_nulls
    from extraction.structured_contracts import StructuredPatch, StructuredField
    c = repair_scope_case
    def plan(*issues):
        return build_correction_plan(StructuredVerdict(valid=False,issues=list(issues)),c.t,len(c.segments),c.draft,c.candidate.state,scoped=True)
    # Negative evidence can justify an actual deletion, not a positive replacement.
    removal = c.issue(c.fmt,'code',action='remove')
    assert (c.fmt,'code','remove') in plan(removal).allowed
    clear = c.issue(c.origin,'code')
    clear_plan = plan(clear)
    assert (c.origin,'code') in clear_plan.clear_targets
    patch, _, converted = normalize_semantic_nulls(c.draft,
        StructuredPatch(upsert=[StructuredField(path=c.origin,local_key='code',value=None)]),
        clear_plan.allowed,StructuredVerdict(valid=False,issues=[clear]),c.t,len(c.segments))
    assert converted == {(c.origin,'code')} and len(patch.remove) == 1 and not patch.upsert
    coupled = c.issue(c.link,'code')
    coupled.targets.extend(removal.targets)
    # A dependent removal is not detached from the blocked replacement.
    assert not plan(coupled).allowed
    # A separate independently grounded issue can authorize the same target.
    assert (c.link,'code','upsert') in plan(c.issue(c.link,'code'),c.issue(c.link,'code',refs=[3])).allowed


@pytest.mark.parametrize('field_name,ref,current', [('link',3,'교육 신청, 교육 취소'),('fmt',2,'정수')])
def test_independent_grounding_of_same_existing_target_only(repair_scope_case,field_name,ref,current):
    from extraction.semantic_correction import build_correction_plan
    c = repair_scope_case; path = getattr(c,field_name)
    issue = c.issue(path,'code')
    original = StructuredVerdict(valid=False,issues=[issue])
    base = dict(issue_id=issue_id(issue),decision='confirmed',basis='explicit',source_indices=[ref],
        current_claim=current,source_claim=c.segments[ref],locations=[dict(path=path,item='code')],reason='독립 원문 확인')
    def apply(**changes):
        response = IssueAuditVerdict.model_validate({'assessments':[dict(base,**changes)]})
        return apply_assessments(response,original,c.t,c.draft,c.candidate.state,c.segments)
    accepted = apply()
    assert accepted.issues[0].source_indices == [ref]
    assert accepted.issues[0].targets == issue.targets and issue_id(accepted.issues[0]) == issue_id(issue)
    assert build_correction_plan(accepted,c.t,len(c.segments),c.draft,c.candidate.state,scoped=True).allowed == {(path,'code','upsert')}
    for changes in (
        dict(basis='absence',source_indices=[],source_claim=''),
        dict(source_indices=[6],source_claim=c.segments[6]),
        dict(source_indices=[ref,6]),
        dict(source_claim='원문에 없는 문장'),
        dict(locations=[dict(path=c.origin,item='code')]),
        dict(current_claim='잘못된 현재 값'),
        dict(basis='entailed'),
    ):
        held = apply(**changes)
        assert not held.valid and not held.issues[0].targets, changes
        assert issue_id(held.issues[0]) == issue_id(issue)
        assert not build_correction_plan(held,c.t,len(c.segments),c.draft,c.candidate.state,scoped=True).allowed
    assert original.issues[0].source_indices == [] and original.issues[0].targets == issue.targets


def test_existing_independent_retry_establishes_grounding_without_extra_stage(repair_scope_case, monkeypatch):
    from core.model_runtime import RecoveryBudget
    from extraction.semantic_reviewer import SemanticReviewer
    from extraction.semantic_correction import build_correction_plan
    c = repair_scope_case
    issue = c.issue(c.link,'code')
    original = StructuredVerdict(valid=False,issues=[issue])
    reviewer = SemanticReviewer(SimpleNamespace(supports_scoped_semantic_review=True,supports_field_semantic_audit=True),
        c.t,c.t.fields,c.source.text,0,c.payload,RecoveryBudget(5),None)
    calls = []
    def review(phase, payload, check, **kwargs):
        assert phase == 'adjudicate'
        calls.append(payload)
        refs = [3] if len(calls) == 2 else []
        response = IssueAuditVerdict.model_validate({'assessments':[dict(issue_id=issue_id(issue),decision='confirmed',
            basis='explicit' if refs else 'absence',source_indices=refs,current_claim='교육 신청, 교육 취소',
            source_claim=c.segments[3] if refs else '',locations=[dict(path=c.link,item='code')],reason='독립 검토')]})
        assert not check(response)
        return response
    monkeypatch.setattr(reviewer,'call_review',review)
    result = reviewer.adjudicate(original,[issue],reviewer.scoped_request(c.candidate,c.draft),c.candidate,c.draft)
    assert len(calls) == 2 and reviewer.budget.remaining == 4
    assert calls[1]['proposed_issues'] == calls[0]['proposed_issues']
    assert result.issues[0].source_indices == [3]
    assert build_correction_plan(result,c.t,len(c.segments),c.draft,c.candidate.state,scoped=True).allowed == {(c.link,'code','upsert')}
    # With no retry budget, an absence confirmation remains unresolved rather
    # than inventing source scope or spending a correction call that cannot work.
    calls.clear()
    reviewer.budget.remaining = 1
    held = reviewer.adjudicate(original,[issue],reviewer.scoped_request(c.candidate,c.draft),c.candidate,c.draft)
    assert len(calls) == 1 and reviewer.budget.remaining == 1
    assert not held.valid and not held.issues[0].targets
    from extraction.semantic_coordinator import review_and_repair
    # The coordinator must also honor executable scope for a raw/recheck
    # verdict that bypassed adjudication, not just a previously held issue.
    monkeypatch.setattr(SemanticReviewer,'review',lambda *args: original)
    def unexpected_call(*args,**kwargs):
        pytest.fail('unexecutable repair must not call the model')
    model = SimpleNamespace(supports_scoped_semantic_review=True,supports_field_semantic_audit=True,
        structured_correct=unexpected_call,structured_review=unexpected_call)
    processor = SimpleNamespace(model=model,template=c.t,fields=c.t.fields)
    budget = RecoveryBudget(5)
    candidate, messages = review_and_repair(processor,c.base,c.draft,c.candidate,c.source,0,len(c.source.text),
        c.payload,budget,None)
    assert messages and candidate == c.candidate and budget.remaining == 5
