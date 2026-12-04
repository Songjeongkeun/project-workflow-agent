"""Initial completion checks must precede repairs; regression guards remain strict."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.model_runtime import RecoveryBudget, ModelError
from core.planning_logic import Source, review_segments
from core.planning_schema import Template, ProjectState
from extraction.completion_coverage import (
    CompletionInventory, CompletionCoverageReview, CompletionReceipt,
    CriterionBinding, SourceConditionSegment, SourceCondition, condition_records,
)
from extraction.structured_contracts import (
    StructuredDraft, StructuredPatch, StructuredField, StructuredVerdict,
    SemanticIssue, SemanticTarget, issue_id,
)
from extraction.semantic_reviewer import SemanticReviewer
from extraction.structured_initial import ingest_initial
from extraction.semantic_validator import new_change_errors
from extraction.semantic_correction import actual_changes
from tests.test_stage3_semantic_review import coverage_from_request, recheck_response
from tests.test_v1880_completion_coverage import (
    Adapter, initial_candidate, inventory, receipt, TEXT, PARTIAL, DISPLAY, COMPLETE, F,
)

FIX = json.loads((Path(__file__).parent/'fixtures/v1885_print_initial_replay.json').read_text(encoding='utf-8'))


def reviewer(model, t, text=TEXT, budget=None):
    return SemanticReviewer(model, t, t.fields, text, 0,
        {'previous_context': '', 'identities': {}}, budget or RecoveryBudget(5), None)


def ordinary_issue():
    return SemanticIssue(kind='classification', description='명시된 완료 조건이 일부 빠져 있다.',
        source_indices=[0], targets=[SemanticTarget(path=F+'done_criteria', local_key='action', action='upsert')])


def test_completion_audit_runs_before_first_repair_even_with_ordinary_issue():
    t, draft, candidate = initial_candidate()
    model = Adapter(respond=lambda p: receipt(inventory(), p['candidate_requirements'], missing=True))
    normal = ordinary_issue()
    verdict = reviewer(model, t).audit_completion(StructuredVerdict(valid=False, issues=[normal]), candidate, draft)
    assert not verdict.valid and len(verdict.issues) == 2
    assert any(i.description == normal.description for i in verdict.issues)
    assert any('결과 표시' in i.description for i in verdict.issues)
    assert len(model.inventory_calls) == len(model.review_calls) == 1


@pytest.mark.parametrize('kind', ['missing', 'unsupported', 'distorted', 'relation', 'regression'])
def test_early_audit_never_overwrites_ordinary_negative_verdict(kind):
    t, draft, candidate = initial_candidate([COMPLETE])
    model = Adapter()
    issue = ordinary_issue(); issue.kind = kind
    verdict = reviewer(model, t).audit_completion(StructuredVerdict(valid=False, issues=[issue]), candidate, draft)
    assert not verdict.valid and any(i.kind == kind for i in verdict.issues)


def test_incomplete_ordinary_review_does_not_turn_into_verified_result():
    t, draft, candidate = initial_candidate()
    model = Adapter()
    result = reviewer(model, t).audit_completion(StructuredVerdict(valid=False, issues=[]), candidate, draft)
    assert not result.valid and not model.inventory_calls


def test_same_source_gap_has_stable_id_when_mapper_reason_changes():
    t, draft, candidate = initial_candidate()
    counter = []
    def respond(p):
        r = receipt(inventory(), p['candidate_requirements'], missing=True)
        counter.append(1)
        for c in r.checks:
            c.reason = f'독립 검토 설명 {len(counter)}'
        return r
    model = Adapter(respond=respond)
    audit = reviewer(model, t)
    first = audit.audit_completion(StructuredVerdict(valid=True, issues=[]), candidate, draft)
    t, changed_draft, changed = initial_candidate([PARTIAL, '기존 결과는 유지한다.'])
    second = audit.audit_completion(StructuredVerdict(valid=True, issues=[]), changed, changed_draft)
    assert first.issues[0].description != second.issues[0].description
    assert issue_id(first.issues[0]) == issue_id(second.issues[0])
    assert not new_change_errors(first, second, actual_changes(draft, changed_draft), t, draft, changed_draft, strict=True)


def test_different_facts_in_same_source_segment_keep_distinct_ids():
    t, draft, candidate = initial_candidate()
    def respond(p):
        r = receipt(inventory(), p['candidate_requirements'], missing=True)
        c = r.checks[0]; c.decision = 'missing'; c.bindings = []; c.missing_feature_ids = ['FEAT-001']
        return r
    result = reviewer(Adapter(respond=respond), t).audit_completion(StructuredVerdict(valid=True, issues=[]), candidate, draft)
    assert len(result.issues) == 2
    assert len({issue_id(i) for i in result.issues}) == 2


def test_early_audit_transport_error_does_not_certify_negative_candidate():
    t, draft, candidate = initial_candidate()
    model = Adapter()
    def fail(p): raise ConnectionError('test unavailable')
    model.completion_inventory = fail
    with pytest.raises(ConnectionError):
        reviewer(model, t, budget=RecoveryBudget(0)).audit_completion(
            StructuredVerdict(valid=False, issues=[ordinary_issue()]), candidate, draft)


class RecordedPrintAdapter:
    supports_completion_coverage = True
    supports_scoped_semantic_review = True
    supports_field_semantic_audit = False

    def __init__(self, *, partial_first=False, corrupt=False):
        self.partial_first = partial_first
        self.corrupt = corrupt
        self.corrections = []
        self.inventory_calls = []
        self.mapping_calls = []
        self.inv = CompletionInventory(segments=[SourceConditionSegment(source_ref=n, facts=[
            SourceCondition.model_validate({k:v for k,v in f.items() if k not in ('fact_id','source_ref')})
            for f in FIX['audit']['facts'] if f['source_ref'] == n])
            for n in range(len(review_segments(FIX['source_text'])))])

    def structured_extract(self, p):
        return StructuredDraft.model_validate(FIX['draft'])

    def structured_review(self, p):
        checks = {c.fact_id:c for c in self._coverage(p['candidate_json'], 0).checks}
        if p['review_phase'] == 'recheck':
            statuses = {}
            for err in p['previous_issues']:
                for fact in condition_records(self.inv):
                    if ('완료 기준 분류 미충족: '+fact['claim']+' / ') in err['description']:
                        statuses[err['issue_id']] = 'unresolved' if checks[fact['fact_id']].decision == 'missing' else 'resolved'
            corrupted = any('인쇄 부수는 0 이상의 정수여야 한다.' in (f['done_criteria'] or [])
                            for f in p['candidate_json']['release_scope']['features'])
            regression = [SemanticIssue(kind='regression', description='교정으로 인쇄 부수의 하한이 1에서 0으로 바뀌었다.',
                source_indices=[7], targets=[SemanticTarget(path=F+'done_criteria', local_key='인쇄 요청 등록', action='upsert')])] if corrupted else []
            return recheck_response(p, statuses=statuses, issues=regression)
        issues = []
        if checks['S6-F0'].decision == 'missing':
            issues = StructuredVerdict.model_validate(FIX['ordinary_verdict']).issues
        return coverage_from_request(p, issues)

    def completion_inventory(self, p):
        self.inventory_calls.append(deepcopy(p))
        return self.inv.model_copy(deep=True)

    def review_completion_coverage(self, p):
        self.mapping_calls.append(deepcopy(p))
        return self._coverage(p['candidate_requirements'], len(self.mapping_calls))

    def _coverage(self, document, iteration):
        original = CompletionCoverageReview.model_validate(FIX['audit']['review'])
        facts = {f['fact_id']: f for f in condition_records(self.inv)}
        features = {f['id']: f for f in document['release_scope']['features']}
        checks = []
        for check in original.checks:
            fact = facts[check.fact_id]
            if fact['disposition'] != 'required':
                checks.append(check); continue
            # Exact logged bindings remain valid. Missing conditions are repaired
            # with the logged source claim in the controlled correction below.
            bound = []
            for binding in check.bindings:
                criteria = features[binding.feature_id]['done_criteria']
                if binding.criterion_quote in criteria:
                    bound.append(CriterionBinding(feature_id=binding.feature_id,
                        criterion_index=criteria.index(binding.criterion_quote), criterion_quote=binding.criterion_quote))
            for fid in fact['feature_ids']:
                criteria = features[fid]['done_criteria']
                if fact['claim'] in criteria:
                    bound.append(CriterionBinding(feature_id=fid, criterion_index=criteria.index(fact['claim']), criterion_quote=fact['claim']))
            # Original 'missing' may have partial bindings; only the added full
            # fact resolves it. Original covered needs its original binding.
            complete = all(any(b.feature_id == fid and (check.decision == 'covered' or b.criterion_quote == fact['claim']) for b in bound) for fid in fact['feature_ids'])
            unique = {(b.feature_id,b.criterion_index):b for b in bound}
            checks.append(CompletionReceipt(fact_id=check.fact_id, decision='covered' if complete else 'missing',
                bindings=list(unique.values()), missing_feature_ids=[] if complete else fact['feature_ids'],
                source_quotes=fact['quotes'], reason=f'현재 후보의 실제 기준 대조 {iteration}'))
        return CompletionCoverageReview(checks=checks)

    def structured_correct(self, p):
        self.corrections.append(deepcopy(p))
        if self.partial_first and len(self.corrections) == 1:
            return StructuredPatch.model_validate(FIX['first_patch'])
        grouped = {}
        checks = {c.fact_id:c for c in self._coverage(p['candidate_json'], 0).checks}
        for fact in condition_records(self.inv):
            if fact['disposition'] != 'required': continue
            for fid in fact['feature_ids']:
                feature = {'FEAT-001':'인쇄 요청 등록','FEAT-002':'인쇄 완료 처리','FEAT-003':'요청 내역 조회'}[fid]
                # Only source facts actually missing in the current candidate.
                field = next(f for f in p['previous_draft']['fields'] if f['path'] == F+'done_criteria' and f['local_key'] == feature)
                old = field['value']
                check = checks[fact['fact_id']]
                if check.decision != 'missing' or fact['claim'] in old: continue
                values, quotes = grouped.setdefault(feature, ([], []))
                values.append(fact['claim']); quotes.extend(fact['quotes'])
        patch = StructuredPatch(upsert=[StructuredField(path=F+'done_criteria', local_key=k,
            mode='append', value=v, quotes=list(dict.fromkeys(q))) for k,(v,q) in grouped.items()])
        if self.corrupt:
            patch.upsert[0].mode = 'set'
            patch.upsert[0].value = ['인쇄 부수는 0 이상의 정수여야 한다.']
        return patch


@pytest.mark.parametrize('partial_first', [False, True])
def test_recorded_print_initial_completes_without_discarding_valid_corrections(partial_first):
    t = Template(Path(__file__).resolve().parents[1]/'templates/planning-template.json')
    model = RecordedPrintAdapter(partial_first=partial_first)
    base = ProjectState()
    processor = SimpleNamespace(model=model, template=t, fields=t.fields)
    events = []
    result = ingest_initial(processor, base, FIX['source_text'], budget=RecoveryBudget(5), trace=lambda e,d: events.append((e,d)))
    assert result.source_review_verified and not result.review_blocked, result.reviews
    assert len(model.corrections) == (2 if partial_first else 1)
    assert len(model.inventory_calls) == 1
    assert not any(e == 'structured_semantic_patch_rejected' for e,_ in events)
    assert base == ProjectState()
    doc = t.export(result.state)
    assert len(doc['release_scope']['features']) == 3
    for f in doc['release_scope']['features']:
        if f['id'] == 'FEAT-001':
            assert any('로그인 계정' in s for s in f['done_criteria'])
            assert any('신청 일시' in s for s in f['done_criteria'])
        if f['id'] == 'FEAT-002':
            assert any('로그인 계정' in s for s in f['done_criteria'])
            assert any('때만' in s for s in f['done_criteria'])
    # Every missing completion target is already known to the FIRST correction.
    assert '인쇄 완료 처리' in str(model.corrections[0]['repair_targets'])


def test_recorded_print_corrupt_correction_is_still_blocked():
    t = Template(Path(__file__).resolve().parents[1]/'templates/planning-template.json')
    model = RecordedPrintAdapter(corrupt=True)
    result = ingest_initial(SimpleNamespace(model=model, template=t, fields=t.fields), ProjectState(),
                            FIX['source_text'], budget=RecoveryBudget(1))
    assert not result.source_review_verified
    assert '인쇄 부수는 0 이상의 정수여야 한다.' not in str(t.export(result.state))


def test_fresh_print_project_runs_initial_route_graph_persistence_and_documents(tmp_path):
    from planning_agent import ClaudeExtractor, build_processor
    from main import Project
    from core.request_planning import RequestPlan, RequestAction, RequestReview
    from core.rule_catalog import expand_requirements
    from document.document_flow import document_status, document_paths, approve_document
    from docx import Document

    class ManagedModel(RecordedPrintAdapter, ClaudeExtractor):
        def plan_request(self, p):
            return RequestPlan(actions=[RequestAction(action='requirements', source_text=p['source_text'])])
        def review_request(self, p):
            return RequestReview(valid=True, issues=[], reviewed_action_indices=[0])
    model = ManagedModel(partial_first=True)
    model.runtime = SimpleNamespace(settings=SimpleNamespace(model='test-recorded', review_model='test-recorded'))
    t = Template(Path(__file__).resolve().parents[1]/'templates/planning-template.json')
    processor = __import__('planning_agent').build_processor(t)
    processor.model = model
    processor.plan_request = model.plan_request
    processor.review_request = model.review_request
    processor.assess = None
    processor.suggest = None
    p = Project(tmp_path, 'PRINT_FIRST', t, processor, diagnostics=True)
    result = p.chat(FIX['source_text'])
    assert all(a['status'] == 'success' for a in result['actions']), result['message']
    assert p.read().source_review_status == 'verified'
    assert len(model.corrections) == 2
    assert not p.read().input_requests
    saved = t.export(p.read())
    assert expand_requirements(json.loads(p.rules_path.read_text(encoding='utf-8'))) == saved
    reopened = Project(tmp_path, 'PRINT_FIRST', t, processor)
    assert t.export(reopened.read()) == saved
    assert document_status(p.output_path)['status'] == 'pending'
    docx, pdf, _ = document_paths(p.output_path)
    word = Document(docx)
    text = '\n'.join([para.text for para in word.paragraphs] + [cell.text for table in word.tables for row in table.rows for cell in row.cells])
    assert '인쇄온' in text and '90일' in text and '로그인 계정' in text
    assert '처리자 사번' in text and '실제 인쇄 완료 일시' in text
    # Check the generated PDF without requiring an external text extractor on PATH.
    # Content is checked in the Word source above; document_status/approve_document
    # also verify that the PDF matches the recorded artifact hash.
    pdf_bytes = pdf.read_bytes()
    assert pdf_bytes.startswith(b'%PDF-')
    assert pdf_bytes.rstrip().endswith(b'%%EOF')
    assert len(pdf_bytes) > 100
    assert approve_document(p.output_path)['status'] == 'approved'
