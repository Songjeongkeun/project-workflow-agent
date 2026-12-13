# 실제 기록 응답과 여러 필드의 근거 계약을 검사하며 새로운 검토 응답은 모의 데이터다.
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState, Template, validate_state
from extraction.assessment_contract import current_evidence_mode, COMPLETION_PATH
from extraction.semantic_correction import build_correction_plan
from extraction.semantic_references import candidate_aliases
from extraction.semantic_validator import apply_assessments, assessment_errors, _assessment_evidence
from extraction.structured_candidate import apply_patch, inspect_candidate
from extraction.structured_contracts import (
    IssueAuditVerdict, SemanticIssue, StructuredDraft, StructuredPatch, StructuredVerdict,
    issue_id, issue_records, issue_locations,
)
from providers.gpt.contract_guidance import eligible_evidence_ids, guide_request
from providers.gpt.schema_adapter import prepare_contract_schema

ROOT = Path(__file__).resolve().parents[1]
P = 'policies.open_considerations'
S = 'data_rules.fields.source'


@pytest.fixture
def replay():
    data = json.loads((ROOT / 'tests/fixtures/semantic_multifield_fix02.json').read_text(encoding='utf8'))
    source = Source(data['source_text'])
    assert sha256(source.text.encode()).hexdigest() == data['source_sha256']
    segments = review_segments(source.text)
    assert len(segments) == 275
    t = Template(ROOT / 'templates/planning-template.json')
    base = ProjectState()
    draft = StructuredDraft.model_validate({'fields': data['original_fields']})
    # This is the recorded rejected candidate, not a new accepted project state.
    trial, report = inspect_candidate(t, base, apply_patch(draft, StructuredPatch.model_validate(data['patch'])),
                                     source, 0, len(source.text))
    assert not report.problems, report.issues
    state = trial.state
    row = next(k for k,v in state.rows.items() if v.path == 'data_rules.fields' and v.label == '시설 코드')
    issue = SemanticIssue.model_validate(data['classification'])
    verdict = StructuredVerdict(valid=False, issues=[issue])
    recorded = deepcopy(data['recorded_assessments'])
    # The isolated fixture includes only the two affected fields plus row identity.
    # Rebind the recorded internal row ID to the actual row ID allocated here.
    for response in recorded:
        a = response['assessments'][0]
        a['issue_id'] = issue_id(issue)
        for loc in a['locations']:
            if loc['path'] == S:
                assert loc['item'] == 'R0015'
                loc['item'] = row
    structured = deepcopy(recorded[0])
    a = structured['assessments'][0]
    a['current_claim'] = ''
    a['current_evidence'] = [
        {'path': P, 'item': None, 'quote': data['patch']['upsert'][0]['value'][1]},
        {'path': S, 'item': row, 'quote': next(f['value'] for f in data['original_fields'] if f['path'] == S)},
    ]
    return SimpleNamespace(data=data, source=source, segments=segments, template=t, state=state,
        draft=report.normalized, row=row, issue=issue, verdict=verdict, recorded=recorded, structured=structured,
        aliases=candidate_aliases(report.normalized, state))


def evaluate(case, raw):
    receipt = IssueAuditVerdict.model_validate(raw)
    errors = assessment_errors(receipt, [case.issue], case.source.text, case.template, case.draft, case.state)
    verdict = apply_assessments(receipt, case.verdict, case.template, case.draft, case.state, case.segments)
    return errors, verdict


@pytest.mark.parametrize('index', [0, 1])
def test_original_recorded_legacy_claim_remains_held(replay, index):
    errors, verdict = evaluate(replay, replay.recorded[index])
    assert not errors
    assert not verdict.valid and not verdict.issues[0].targets
    assert issue_locations(verdict.issues[0]) == tuple(replay.issue.targets)


def test_structured_current_values_keep_existing_targets_without_accepting_candidate(replay):
    state_before = replay.state.model_copy(deep=True)
    draft_before = replay.draft.model_copy(deep=True)
    verdict_before = replay.verdict.model_copy(deep=True)
    errors, verdict = evaluate(replay, replay.structured)
    assert not errors
    assert not verdict.valid  # an independently confirmed error is NOT a valid candidate
    assert verdict.issues[0].targets == replay.issue.targets
    assert issue_id(verdict.issues[0]) == issue_id(replay.issue)
    assert replay.state == state_before and replay.draft == draft_before and replay.verdict == verdict_before
    validate_state(replay.template, replay.state)
    # Evidence may retain existing allowed targets, never introduce other write authority.
    old = build_correction_plan(replay.verdict, replay.template, len(replay.segments), replay.draft, replay.state, scoped=True)
    new = build_correction_plan(verdict, replay.template, len(replay.segments), replay.draft, replay.state, scoped=True)
    assert new.allowed == old.allowed and new.original_allowed == old.original_allowed


@pytest.mark.parametrize('mutation', [
    'missing_receipt', 'duplicate_receipt', 'wrong_quote', 'substring', 'wrong_row', 'wrong_path',
    'unrelated_receipt', 'missing_location', 'whole_row_location', 'null_quote', 'wrong_source',
    'second_recorded_source', 'partial_current_claim_only', 'swapped_quotes', 'wrong_list_item',
])
def test_incomplete_or_unrelated_proofs_never_grant_write_authority(replay, mutation):
    raw = deepcopy(replay.structured)
    a = raw['assessments'][0]
    p = a['current_evidence']
    if mutation == 'missing_receipt': p.pop()
    elif mutation == 'duplicate_receipt': p.append(deepcopy(p[0]))
    elif mutation == 'wrong_quote': p[0]['quote'] += ' 변경'
    elif mutation == 'substring': p[1]['quote'] = p[1]['quote'][:5]
    elif mutation == 'wrong_row': p[1]['item'] = 'R9999'
    elif mutation == 'wrong_path': p[1]['path'] = 'data_rules.fields.name'
    elif mutation == 'unrelated_receipt': p.append({'path':'data_rules.fields.name','item':replay.row,'quote':'시설 코드'})
    elif mutation == 'missing_location': a['locations'].pop()
    elif mutation == 'whole_row_location': a['locations'][1]['path'] = 'data_rules.fields'
    elif mutation == 'null_quote': p[1]['quote'] = None
    elif mutation == 'wrong_source': a['source_claim'] = '원문에 없는 문장'
    elif mutation == 'second_recorded_source': a['source_claim'] = replay.recorded[1]['assessments'][0]['source_claim']
    elif mutation == 'partial_current_claim_only': a['current_claim'] = p[0]['quote']; p.clear()
    elif mutation == 'swapped_quotes': p[0]['quote'],p[1]['quote'] = p[1]['quote'],p[0]['quote']
    elif mutation == 'wrong_list_item': p[0]['item'] = p[0]['quote']
    old = replay.state.model_copy(deep=True)
    _, verdict = evaluate(replay, raw)
    assert not verdict.valid and not verdict.issues[0].targets
    assert replay.state == old


@pytest.mark.parametrize('decision', ['rejected', 'uncertain'])
def test_structured_proofs_do_not_change_nonconfirmation_contract(replay, decision):
    raw = deepcopy(replay.structured)
    a = raw['assessments'][0]
    a['decision'] = decision
    a['current_claim'] = a['current_evidence'][0]['quote']
    errors, verdict = evaluate(replay, raw)
    assert 'semantic_assessment_unexpected_current_evidence' in errors
    assert not verdict.valid and not verdict.issues[0].targets


@pytest.mark.parametrize('kind,targets,expected', [
    ('classification', [(P,None,'upsert'),(S,'row','upsert')], 'multi_field'),
    ('classification', [(S,'row1','upsert'),(S,'row2','upsert')], 'multi_field'),
    ('classification', [(P,None,'upsert')], None),
    ('classification', [(P,None,'upsert'),(P,None,'upsert')], None),
    ('classification', [(P,None,'upsert'),(S,'row','remove')], None),
    ('missing', [(P,None,'upsert'),(S,'row','upsert')], None),
    ('classification', [(COMPLETION_PATH,'row','upsert')], 'completion'),
    ('classification', [(COMPLETION_PATH,'row','upsert'),(S,'row','upsert')], None),
    ('classification', [(P,None,'upsert'),('data_rules.fields.related_features','row','upsert')], None),
    ('classification', [(P,None,'upsert'),('',None,'upsert')], None),
])
def test_shared_gpt_eligibility_does_not_expand_unrelated_contracts(kind, targets, expected):
    targets = [dict(path=p, local_key=k, action=a) for p,k,a in targets]
    assert current_evidence_mode(kind, targets) == expected
    assert eligible_evidence_ids([dict(issue_id='SI-test',kind=kind,targets=targets)]) == (['SI-test'] if expected else [])


def test_native_schema_and_prompt_match_common_scope(replay):
    payload = {'review_phase':'adjudicate','proposed_issues':issue_records([replay.issue])}
    saved = deepcopy(payload)
    schema = IssueAuditVerdict.model_json_schema()
    wire, prompt = guide_request(payload, 'task', 'IssueAuditVerdict', review=True)
    assert payload == saved and wire['gpt_current_evidence_eligible_issue_ids'] == [issue_id(replay.issue)]
    assert '각 기존 대상의 정확한 path/item' in prompt
    plan = prepare_contract_schema(IssueAuditVerdict, payload=payload)
    assert plan.reason == 'issue_audit_current_evidence_scope' and plan.native is not None
    for branch in plan.native['$defs']['IssueAssessment']['anyOf']:
        props = branch['properties']
        assert (props['current_evidence'].get('maxItems') != 0) == (props['decision']['enum'] == ['confirmed'])
    assert IssueAuditVerdict.model_json_schema() == schema


@pytest.mark.parametrize('subject,retention,excluded', [
    ('도서 대여 내역', '30일', '외부 결제'),
    ('교육 신청 내역', '60일', '자동 문자 알림'),
])
def test_other_domains_use_same_proof_contract(subject, retention, excluded):
    text = f'{subject}은 {retention} 보관한다. {excluded}은 이번 출시에서 제외한다.'
    source = Source(text)
    segments = review_segments(text)
    template = Template(ROOT / 'templates/planning-template.json')
    paths = ['release_scope.out_of_scope', 'data_rules.storage_and_management']
    misplaced = f'{subject} {retention} 보관'
    stored = f'{subject} 보관'
    draft = StructuredDraft.model_validate({'fields': [
        {'path': paths[0], 'value': [excluded, misplaced], 'quotes': segments},
        {'path': paths[1], 'value': stored, 'quotes': [segments[0]]},
    ]})
    trial, report = inspect_candidate(template, ProjectState(), draft, source, 0, len(text))
    assert not report.problems, report.issues
    issue = SemanticIssue.model_validate({'kind':'classification', 'description':'확정 보관 기간이 제외 범위에 잘못 분류됐다.',
        'source_indices':[0], 'targets':[{'path':p,'local_key':None,'action':'upsert'} for p in paths]})
    original = StructuredVerdict(valid=False, issues=[issue])
    response = IssueAuditVerdict.model_validate({'assessments':[{
        'issue_id':issue_id(issue),'decision':'confirmed','basis':'explicit','source_indices':[0],
        'source_claim':segments[0],'current_claim':'','reason':'독립 검토',
        'locations':[{'path':p,'item':None} for p in paths],
        'current_evidence':[{'path':paths[0],'item':None,'quote':misplaced},{'path':paths[1],'item':None,'quote':stored}]
    }]})
    assert not assessment_errors(response,[issue],text,template,report.normalized,trial.state)
    result = apply_assessments(response,original,template,report.normalized,trial.state,segments)
    assert not result.valid and result.issues[0].targets == issue.targets
    invalid = response.model_copy(deep=True)
    invalid.assessments[0].current_evidence[1].quote += ' 변경'
    held = apply_assessments(invalid,original,template,report.normalized,trial.state,segments)
    assert not held.valid and not held.issues[0].targets
