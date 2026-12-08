"""명시적 부재와 미기재의 분리, 실제 교정 결과만 인정하는 독립 검증 회귀."""
from pathlib import Path

import pytest

from core.planning_logic import Source, review_segments, coverage_issues
from core.planning_schema import CoverageTarget, ProjectState, Template
from extraction.structured_candidate import apply_patch, inspect_candidate
from extraction.structured_contracts import (
    StructuredDraft, StructuredField, StructuredPatch, SemanticIssue, SemanticTarget,
    CoverageVerdict, AuditedCoverage, AuditedFact, RecheckVerdict, PriorIssueCheck,
    ChangeCheck, issue_id,
)
from extraction.semantic_references import actual_location, candidate_aliases, coverage_read_catalog
from extraction.semantic_correction import actual_changes, inspect_semantic_patch
from extraction.semantic_reviewer import (
    coverage_errors, recheck_change_scope, retain_unapplied_resolutions, recheck_errors, merge_recheck,
    request_semantic_coverage,
)
from tests.test_token4_completion_optimization import form, payload, make_semantic

TEMPLATE = Path(__file__).resolve().parents[1] / 'templates' / 'planning-template.json'
SCREEN = 'user_experience.screens.screen_or_step'
INPUT = 'user_experience.screens.input_fields'
LINK = 'user_experience.screens.related_features'
POLICY = 'policies.eligibility_and_permissions'
TEXT = '상태 확인 화면\n입력 항목: 없음\n관리자만 처리할 수 있다.'
SEGS = review_segments(TEXT)


def f(path, value, quote, key=None, **kw):
    return StructuredField(path=path, value=value, local_key=key, quotes=[quote] if quote else [], **kw)


def inspect(draft, text=TEXT):
    template = Template(TEMPLATE)
    result, report = inspect_candidate(template, ProjectState(), draft, Source(text), 0, len(text))
    return template, result, report


def draft_for(*fields):
    return StructuredDraft(fields=[f(SCREEN, '상태 확인 화면', SEGS[0], 'view'), *fields])


def coverage(ref, target):
    return CoverageVerdict(valid=True, issues=[], coverage=[AuditedCoverage(source_ref=n, facts=[AuditedFact(
        description=s, disposition='represented' if n == ref else 'not_requirement',
        targets=[target] if n == ref else [], reason='원문 비교', issue_indices=[])])
        for n, s in enumerate(SEGS)])


def test_explicit_absence_is_stored_with_source_and_readable_after_round_trip():
    t, r, report = inspect(draft_for(f(INPUT, [], SEGS[1], 'view')))
    assert not report.issues
    assert len(report.normalized.fields) == 2
    saved = ProjectState.model_validate_json(r.state.model_dump_json())
    cell = saved.cells[INPUT+'@R0001']
    assert cell.value == [] and cell.evidence[0].quote == SEGS[1]
    assert t.export(saved)['user_experience']['screens'][0]['input_fields'] == []
    aliases = candidate_aliases(report.normalized, saved)
    target = CoverageTarget(path=INPUT, item='R0001')
    assert actual_location(target, t, saved, aliases)
    assert any(row['path'] == INPUT and row['item'] == 'R0001'
               for row in coverage_read_catalog(t, saved, aliases))
    assert not coverage_errors(coverage(1, target), TEXT, t, report.normalized, saved)
    assert any(e.startswith('coverage_explicit_empty_unrelated_evidence:')
               for e in coverage_errors(coverage(2, target), TEXT, t, report.normalized, saved))
    # 기존 변경/보존 검증에서 공란을 무조건 근거로 인정하지 않는다.
    assert any(e.startswith('coverage_unrepresented_target:') for e in coverage_issues(
        coverage(1, target), TEXT, t, saved, aliases, required=True))


@pytest.mark.parametrize('value,quote', [(None, None), ([], None), (None, SEGS[1])])
def test_unspecified_values_are_not_stored_or_readable(value, quote):
    t, r, report = inspect(draft_for(f(INPUT, value, quote, 'view')))
    assert not report.issues
    assert INPUT+'@R0001' not in r.state.cells
    target = CoverageTarget(path=INPUT, item='R0001')
    assert not actual_location(target, t, r.state, candidate_aliases(report.normalized,r.state))


def test_unrelated_domain_and_invalid_empty_evidence_and_links():
    text='팀원 없음. 기획 단계다.'
    t, r, report = inspect(StructuredDraft(fields=[f('overview.team_members', [], '팀원 없음.')]), text)
    assert not report.issues and r.state.cells['overview.team_members'].value == []
    _, _, invalid = inspect(draft_for(f(INPUT, [], '원문에 없는 인용', 'view')))
    assert invalid.issues
    _, r, report = inspect(draft_for(f(LINK, [], SEGS[1], 'view')))
    assert not report.issues and LINK+'@R0001' not in r.state.cells
    _, _, invalid = inspect(draft_for(f(INPUT, [], SEGS[1], 'view', mode='append')))
    assert invalid.issues


def test_empty_upsert_cannot_erase_populated_field_and_duplicate_is_no_effect():
    empty = f(INPUT, [], SEGS[1], 'view')
    before = draft_for(f(INPUT, ['검색어'], SEGS[0], 'view'))
    patch = StructuredPatch(upsert=[empty])
    with pytest.raises(ValueError, match='explicit_removal_required'):
        apply_patch(before, patch)
    allowed = {(INPUT, 'view', 'upsert')}
    assert inspect_semantic_patch(draft_for(empty), patch, allowed) == ['semantic_repair_no_effect']
    assert apply_patch(draft_for(), patch) == draft_for(empty)


def test_missing_label_receipt_is_restored_but_not_missing_content():
    p = payload(form()); label = next(s['index'] for s in p['source_segments'] if s['text']=='완료 기준:')
    body = next(s['index'] for s in p['source_segments'] if s['text']=='- 상태를 유지한다.')
    events=[]
    def request(wire, *a, **kw):
        response = make_semantic(wire)
        response.coverage = [e for e in response.coverage if e.source_ref not in {label, body}]
        return response
    result=request_semantic_coverage(request,p,trace=lambda e,d:events.append((e,d)))
    by_ref={e.source_ref:e for e in result.coverage}
    assert by_ref[label].facts[0].disposition=='not_requirement' and body not in by_ref
    assert ('semantic_coverage_label_receipt_restored', {'source_refs':[label]}) in events
    other=payload('자연어 입력\n완료 기준:\n처리한다.')
    result=request_semantic_coverage(lambda w,*a,**kw: make_semantic(w).model_copy(update={
        'coverage':[e for e in make_semantic(w).coverage if e.source_ref!=1]}),other)
    assert 1 not in {e.source_ref for e in result.coverage}


def recheck_fixture():
    before=draft_for(f(INPUT, [], SEGS[1], 'view'))
    after=apply_patch(before,StructuredPatch(upsert=[f(POLICY,SEGS[2],SEGS[2])]))
    t, br, _=inspect(before); _, ar, _=inspect(after)
    changes=actual_changes(before,after)
    absent=SemanticIssue(kind='missing',description='입력 항목 없음',source_indices=[1],targets=[
        SemanticTarget(path=INPUT,local_key='view',action='upsert')])
    policy=SemanticIssue(kind='missing',description=SEGS[2],source_indices=[2],targets=[
        SemanticTarget(path=POLICY,action='upsert')])
    previous=[absent,policy]
    verdict=RecheckVerdict(valid=True,issues=[],issue_checks=[
        PriorIssueCheck(issue_id=issue_id(absent),status='resolved',locations=[CoverageTarget(path=INPUT,item='R0001')],reason='반영됨'),
        PriorIssueCheck(issue_id=issue_id(policy),status='resolved',locations=[CoverageTarget(path=POLICY,item=None)],reason='반영됨')],
        change_checks=[ChangeCheck(path=POLICY,status='supported',source_indices=[2],reason='원문 일치')])
    return t,br,ar,before,after,changes,previous,verdict


def test_no_change_resolution_is_retained_and_other_valid_change_kept():
    t,br,ar,before,after,changes,previous,verdict=recheck_fixture()
    def errors(v):
        return recheck_errors(v,previous,changes,TEXT,t,after,ar.state,previous_draft=before,previous_state=br.state)
    assert 'semantic_recheck_resolution_without_change' in errors(verdict)
    assert 'semantic_recheck_invalid_resolved_location' not in errors(verdict)
    scope=recheck_change_scope(previous,changes,t,before,after)
    assert [r['resolved_allowed_by_change'] for r in scope]==[False,True]
    events=[]
    normalized=retain_unapplied_resolutions(verdict,scope,trace=lambda e,d:events.append((e,d)))
    assert not errors(normalized)
    assert verdict.issue_checks[0].status=='resolved'
    assert [c.status for c in normalized.issue_checks]==['unresolved','resolved']
    merged=merge_recheck(normalized,previous,changes,segments=SEGS)
    assert not merged.valid and merged.issues==previous[:1]
    assert events[0][1]['issue_ids']==[issue_id(previous[0])]


def test_false_positive_with_real_unchanged_explicit_absence_can_be_proved():
    t,br,ar,before,after,changes,previous,verdict=recheck_fixture()
    verdict.issue_checks[0].status='false_positive'
    assert not recheck_errors(verdict,previous,changes,TEXT,t,after,ar.state,previous_draft=before,previous_state=br.state)
    assert merge_recheck(verdict,previous,changes,segments=SEGS).valid


@pytest.mark.parametrize('fault', ['unknown_id','duplicate','missing','bad_reason','invalid_changed_location','missing_change_receipt'])
def test_actual_invalid_receipts_still_rejected(fault):
    t,br,ar,before,after,changes,previous,verdict=recheck_fixture()
    if fault=='unknown_id': verdict.issue_checks[0].issue_id='SI-unknown'
    elif fault=='duplicate': verdict.issue_checks[1]=verdict.issue_checks[0].model_copy()
    elif fault=='missing': verdict.issue_checks.pop()
    elif fault=='bad_reason': verdict.issue_checks[0].reason=' '
    elif fault=='invalid_changed_location': verdict.issue_checks[1].locations=[CoverageTarget(path=POLICY,item='R9999')]
    elif fault=='missing_change_receipt': verdict.change_checks=[]
    normalized=retain_unapplied_resolutions(verdict,recheck_change_scope(previous,changes,t,before,after))
    assert recheck_errors(normalized,previous,changes,TEXT,t,after,ar.state,previous_draft=before,previous_state=br.state)
