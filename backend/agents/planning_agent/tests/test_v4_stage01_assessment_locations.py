# 실제 최초 분석 응답 재생 및 공통 검토 위치 안전성을 검사하며 API는 호출하지 않는다.
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import (CoverageTarget, LABELS, ProjectState,
    SYSTEM_OWNED_PATHS, Template, validate_state)
from extraction.semantic_references import (actual_location, assessment_read_locations,
    candidate_aliases, coverage_read_catalog, normalize_assessment_locations)
from extraction.semantic_reviewer import REVIEW_PROMPTS, REVIEW_SCHEMAS
from extraction.semantic_validator import apply_assessments, assessment_errors
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import (IssueAuditVerdict, SemanticIssue,
    SemanticTarget, StructuredDraft, StructuredField, StructuredPatch, StructuredVerdict, issue_id)
from extraction.structured_initial import ingest_initial

ROOT = Path(__file__).resolve().parents[1]


class UnrecordedRequest(BaseException):
    # 기록에 없는 요청에 대해 응답을 지어내지 않고 재생을 중단한다.
    pass


class RecordedInitial:
    supports_partitioned_initial = True
    supports_scoped_semantic_review = True
    supports_field_semantic_audit = True
    supports_completion_coverage = True
    supports_completion_binding_audit = False
    supports_separate_review_recovery = True
    supports_independent_semantic_recovery = True
    supports_scoped_completion_classification = True
    supports_explicit_form_links = True
    preserve_form_completion_blocks = True

    def __init__(self, recording):
        self.draft = recording['initial']
        self.pending = deepcopy(recording['replies'])
        self.calls = []
        self.requests = []

    def structured_extract(self, payload):
        # The trace stores the decoded, combined draft, not the raw provider response.
        self.calls.append('extract_' + payload['extraction_part'])
        result = StructuredDraft.model_validate({'fields': [f for f in self.draft['fields']
                                                if f['path'] in payload['fields']]})
        result._form_completion_preserved = True  # observed in both recordings
        return result

    def pop(self, phase, payload, schema):
        self.calls.append(phase)
        self.requests.append(deepcopy(payload))
        if not self.pending or self.pending[0]['phase'] != phase:
            raise UnrecordedRequest(phase)
        entry = self.pending.pop(0)
        return schema.model_validate(entry['response'])

    def structured_review(self, payload):
        phase = payload['review_phase']
        return self.pop(phase, payload, REVIEW_SCHEMAS[phase])

    def structured_correct(self, payload):
        return self.pop('correct', payload, StructuredPatch)

    def completion_inventory(self, payload):
        raise UnrecordedRequest('completion_inventory')

    def review_completion_coverage(self, payload):
        raise UnrecordedRequest('review_completion_coverage')


@pytest.fixture(scope='module')
def recording():
    doc = json.loads((ROOT / 'tests/fixtures/v4_stage01_initial_replay.json').read_text(encoding='utf8'))
    assert sha256(doc['source_text'].encode()).hexdigest() == doc['source_sha256']
    assert doc['recordings']['success']['initial_request_hashes'] == doc['recordings']['failure']['initial_request_hashes']
    return doc


def recording_with_stage03_policy_restored(recording):
    # 후속 오류 검사를 위해 기록 응답 중 별도 정책 검토 부분만 복원한 파생 테스트 데이터다.
    rec = deepcopy(recording['recordings']['failure'])
    source = review_segments(recording['source_text'])[176]
    value = source.partition(':')[2].strip()
    path = 'data_rules.storage_and_management'
    field = next(f for f in rec['initial']['fields'] if f['path'] == path)
    assert value not in field['value'] and source not in field['quotes']
    field['value'] += ' ' + value
    field['quotes'].append(source)
    rec['expected']['json']['data_rules']['storage_and_management'] += ' ' + value
    for reply in rec['replies']:
        if reply['phase'] == 'coverage':
            for entry in reply['response']['coverage']:
                if entry['source_ref'] == 176:
                    assert len(entry['facts']) == 1
                    entry['facts'][0]['targets'] = [{'path': path, 'item': None}]
    return rec


@pytest.mark.parametrize('kind', ['success', 'failure'])
def test_recorded_initial_replay_keeps_output_and_actual_validation(recording, kind):
    rec = (recording['recordings'][kind] if kind == 'success'
           else recording_with_stage03_policy_restored(recording))
    template = Template(ROOT / 'templates/planning-template.json')
    base = ProjectState(initial_input_status='accepted', initial_document_id='DOC-000001',
        initial_document_digest=recording['source_raw_sha256'], initial_template_version='1.0',
        initial_registered_at=rec['registered_at'], initial_analysis_status='pending')
    snapshot = base.model_copy(deep=True)
    model = RecordedInitial(rec)
    fields = {p: {'type': k, 'label': LABELS[p]} for p, k in template.fields.items()
              if p not in SYSTEM_OWNED_PATHS}
    budget, events = RecoveryBudget(), []
    def execute():
        return ingest_initial(SimpleNamespace(template=template, fields=fields, model=model), base,
            recording['source_text'], recording['source_name'], budget=budget,
            trace=lambda e,d: events.append((e,d)))

    if kind == 'success':
        result = execute()
        assert result.source_review_verified
        assert result.reviews == rec['expected']['warnings']
        assert template.export(result.state) == rec['expected']['json']
        validate_state(template, result.state)
        assert model.calls == ['extract_core','extract_dependent'] + [x['phase'] for x in rec['replies']]
    else:
        # With the independent Stage03 policy omission restored in this derived fixture,
        # Stage 2 intentionally retires a proven non-requirement before correction.
        # The unmodified historical recheck has an extra, now-stale issue receipt.
        # It must fail closed, not be silently accepted or manufacture a new reply.
        with pytest.raises(UnrecordedRequest, match='^recheck$'):
            execute()
        assert model.calls == ['extract_core','extract_dependent'] + [x['phase'] for x in rec['replies']] + ['recheck']
        rechecks = [p for p in model.requests if p.get('review_phase') == 'recheck']
        assert len(rechecks) == 2
        assert all(p['candidate_json'] == rec['expected']['json'] for p in rechecks)
        retired = [d for e,d in events if e == 'structured_document_absence_findings_resolved']
        assert len(retired) == 1
        retired_ids = {iid for proof in retired[0]['proofs'] for iid in proof['issue_ids']}
        assert retired_ids and retired_ids.isdisjoint(i['issue_id'] for i in rechecks[0]['previous_issues'])
        assert retired_ids <= {c['issue_id'] for c in rec['replies'][-1]['response']['issue_checks']}
        assert 'semantic_recheck_invalid_issue_check' in rechecks[1]['recovery_feedback']['issues']
    assert not model.pending
    assert base == snapshot
    assert budget.remaining == 4
    failures = [d for e,d in events if e == 'model_stage_failure']
    assert [d['stage'] for d in failures] == (['structured_review_coverage'] if kind == 'success'
        else ['structured_review_coverage', 'structured_review_recheck'])
    assert not any(e == 'structured_semantic_adjudication_failed' for e,d in events)
    normalized = [d for e,d in events if e == 'structured_semantic_assessment_locations_normalized']
    requests = [p for p in model.requests if p.get('review_phase') == 'adjudicate']
    if kind == 'success':
        assert not normalized and not requests
    else:
        assert len(normalized) == len(requests) == 2
        assert all(d['response']['assessments'][0]['locations'][0]['item'] is None for d in normalized)
        for req in requests:
            assert req['assessment_read_locations']['policies.open_considerations'] == [None]
            assert 'R0025' in req['assessment_read_locations']['data_rules.fields.source']
        # The old proof is still insufficient; reference normalization alone cannot grant write authority.
        assert any(e == 'structured_semantic_adjudication_retry' for e,d in events)
        assert any(e == 'structured_semantic_review' and any(
            not i['targets'] and '독립 판단 보류' in i['description'] for i in d['response']['issues'])
            for e,d in events)


@pytest.fixture
def case():
    template = Template(ROOT / 'templates/planning-template.json')
    text = ('모바일 앱과 자동 결제는 이번 출시에서 제외한다. 목록 검색 기능을 제공한다. '
            '검색어를 입력하면 결과를 표시한다. 내역은 30일 보관한다.')
    source = Source(text)
    draft = StructuredDraft(fields=[
        StructuredField(path='release_scope.out_of_scope', value=['모바일 앱','자동 결제'],
                        quotes=['모바일 앱과 자동 결제는 이번 출시에서 제외한다.']),
        StructuredField(path='release_scope.features.name', local_key='검색', value='목록 검색',
                        quotes=['목록 검색 기능을 제공한다.']),
        StructuredField(path='release_scope.features.done_criteria', local_key='검색',
                        value=['검색어를 입력하면 결과를 표시한다.'],
                        quotes=['검색어를 입력하면 결과를 표시한다.']),
    ])
    trial, report = inspect_candidate(template, ProjectState(), draft, source, 0, len(text))
    assert not report.problems, report.issues
    issue = SemanticIssue(kind='missing', description='보관 정책이 누락됐다.', source_indices=[3],
        targets=[SemanticTarget(path='data_rules.storage_and_management', local_key=None, action='upsert')])
    audit = IssueAuditVerdict.model_validate({'assessments':[{
        'issue_id': issue_id(issue), 'decision':'confirmed', 'basis':'explicit', 'source_indices':[3],
        'current_claim':'모바일 앱', 'current_evidence':[], 'source_claim':'내역은 30일 보관한다.',
        'locations':[{'path':'release_scope.out_of_scope', 'item':'모바일 앱'}], 'reason':'독립 검토'}]})
    return SimpleNamespace(template=template, source=source, draft=report.normalized, state=trial.state,
        aliases=candidate_aliases(report.normalized, trial.state), issue=issue, audit=audit)


def normalize(case, audit=None):
    return normalize_assessment_locations(audit if audit is not None else case.audit,
        case.template, case.state, case.aliases)


def errors(case, audit):
    return assessment_errors(audit, [case.issue], case.source.text, case.template, case.draft, case.state)


def test_exact_list_member_is_canonicalized_without_state_or_claim_changes(case):
    original = case.audit.model_copy(deep=True)
    before = case.state.model_copy(deep=True)
    assert 'semantic_assessment_invalid_read_location' in errors(case, case.audit)
    result = normalize(case)
    expected = original.model_copy(deep=True)
    expected.assessments[0].locations[0].item = None
    assert result == expected
    assert case.audit == original and case.state == before
    assert not errors(case, result)
    assert normalize(case, result) is result


@pytest.mark.parametrize('fault', ['not_present', 'partial_match', 'no_claim', 'duplicate',
    'no_evidence', 'missing_cell', 'empty', 'text_field', 'unknown_path', 'row_member', 'wrong_row', 'system'])
def test_unproven_or_wrong_location_is_not_normalized(case, fault):
    audit = case.audit.model_copy(deep=True)
    a = audit.assessments[0]
    loc = a.locations[0]
    path = loc.path
    if fault == 'not_present': loc.item = a.current_claim = '외부 연동'
    elif fault == 'partial_match': loc.item = a.current_claim = '모바일'
    elif fault == 'no_claim': a.current_claim = '자동 결제'
    elif fault == 'duplicate': case.state.cells[path].value = ['모바일 앱','모바일 앱']
    elif fault == 'no_evidence': case.state.cells[path].evidence = []
    elif fault == 'missing_cell': case.state.cells.pop(path)
    elif fault == 'empty': case.state.cells[path].value = []
    elif fault == 'text_field': loc.path = 'overview.summary'
    elif fault == 'unknown_path': loc.path = 'release_scope.not_a_field'
    elif fault == 'row_member': loc.path = 'release_scope.features.done_criteria'; loc.item = a.current_claim = '검색어를 입력하면 결과를 표시한다.'
    elif fault == 'wrong_row': loc.path = 'release_scope.features.done_criteria'; loc.item = 'R9999'
    elif fault == 'system': loc.path = 'release_scope.features.id'
    assert normalize(case, audit) is audit
    assert 'semantic_assessment_invalid_read_location' in errors(case, audit)


def test_catalog_uses_existing_cell_boundary_and_protects_missing_values(case):
    allowed = assessment_read_locations(case.template, case.state, case.aliases)
    assert allowed['release_scope.out_of_scope'] == [None]
    assert 'data_rules.storage_and_management' not in allowed
    assert 'release_scope.features.id' not in allowed
    flat = {(path,item) for path,items in allowed.items() for item in items}
    old = {(r['path'],r['item']) for r in coverage_read_catalog(case.template,case.state,case.aliases)}
    assert flat == old
    assert all(actual_location(CoverageTarget(path=p,item=i),case.template,case.state,case.aliases) for p,i in flat)
    assert '단일 목록 필드도 하나의 셀' in REVIEW_PROMPTS['adjudicate']
    assert 'assessment_read_locations' not in REVIEW_PROMPTS['accuracy']


def test_existing_row_reference_remains_unchanged(case):
    rid = next(iter(case.state.rows))
    audit = case.audit.model_copy(deep=True)
    audit.assessments[0].locations = [CoverageTarget(path='release_scope.features.done_criteria',item=rid)]
    assert normalize(case, audit) is audit
    assert not errors(case,audit)


def test_read_reference_does_not_grant_unrelated_write_authority(case):
    audit = normalize(case)
    assert not errors(case,audit)
    original = StructuredVerdict(valid=False,issues=[case.issue])
    result = apply_assessments(audit, original, case.template, case.draft, case.state,
        review_segments(case.source.text))
    assert not result.valid
    assert not result.issues[0].targets
    assert original.issues[0].targets == case.issue.targets
    assert 'data_rules.storage_and_management' not in case.state.cells
