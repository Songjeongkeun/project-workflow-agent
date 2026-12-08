"""FINAL07 recorded prefix + explicitly simulated final review, then real document IO.
No real provider requests. Successful receipts exercise the gate, not LLM accuracy.
"""
import json
import re
import unicodedata
from itertools import zip_longest
from copy import deepcopy
from types import SimpleNamespace

import pytest

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import Source
from core.planning_schema import ProjectState
from extraction.completion_coverage import CompletionCoverageReview
from extraction.semantic_reviewer import REVIEW_SCHEMAS
from extraction.structured_initial import ingest_initial
from proposals.proposal_flow import handoff_status, record_source_review
from document.document_flow import document_paths, document_status, generate_document
from tests.test_final07_structure_recovery import recorded, FollowupReplay

# Test-only evidence mapping: source reference -> feature number -> exact criterion
# indices in the 39-item candidate. The existing receipt also retains its bindings.
# These are human-specified hypothetical reviewer decisions, not recorded replies.
BINDINGS = {
    23: {1: [5]}, 37: {3: [3]}, 44: {4: [3]}, 51: {5: [3]},
    75: {1: [6]}, 76: {1: [6]}, 77: {1: [7]}, 78: {1: [7]},
    81: {5: [4]}, 83: {2: [2]}, 84: {2: [2]}, 88: {4: [3]},
    89: {3: [3], 4: [3]}, 90: {3: [3], 4: [3]},
    95: {3: [9], 4: [7], 5: [3]}, 96: {1: [5]},
    97: {2: [3], 3: [4], 4: [6]}, 98: {2: [3], 3: [4], 4: [6]},
    103: {1: [10]}, 108: {1: [11]}, 113: {3: [6]},
    115: {3: [5], 4: [5]}, 116: {3: [5], 4: [5]},
    117: {3: [5], 4: [5]}, 118: {3: [5], 4: [5]}, 123: {4: [4]},
    125: {1: [9], 3: [7]}, 165: {1: [8]}, 166: {3: [8]},
}


class FinalReviewSimulation(FollowupReplay):
    def __init__(self, case, outcome):
        super().__init__(case, 'correct')
        self.final_outcome = outcome
        self.final_requests = []
        self.final_completion_requests = []

    def structured_review(self, p):
        phase = p['review_phase']
        if not self.followup_requests or phase == 'recheck':
            return super().structured_review(p)
        assert p['verification_kind'] == 'final'
        assert [len(f['done_criteria']) for f in p['candidate_json']['release_scope']['features']] == [12,4,10,8,5]
        self.final_requests.append(deepcopy(p))
        self.final_phases.append(phase)
        if self.final_outcome == 'review_failure':
            raise ModelError('simulated unavailable final reviewer', kind='request_rejected')
        if phase == 'coverage':
            # All original represented locations must still be checked by production
            # validators. Original coverage had no missing issues. This is a
            # simulated fresh decision, not replaying a historical final response.
            raw = deepcopy(self.x.f['replies'][0]['response'])
            assert raw['valid'] and not raw['issues']
            return REVIEW_SCHEMAS[phase].model_validate(raw)
        assert phase == 'accuracy'
        assert not p['missing_issues']
        return REVIEW_SCHEMAS[phase].model_validate({'valid':True, 'issues':[], 'missing_checks':[],
            'field_audit':{'supported':[f['review_index'] for f in p['current_draft']], 'problems':[], 'uncertain':[]}})

    def review_completion_coverage(self, p):
        if not self.followup_requests:
            return super().review_completion_coverage(p)
        self.final_completion_requests.append(deepcopy(p))
        raw = deepcopy(self.x.f['replies'][5]['response'])
        facts = {f['fact_id']:f for f in p['source_conditions']}
        active = {f['id']:f for f in p['candidate_requirements']['release_scope']['features']}
        assert set(facts) == {c['fact_id'] for c in raw['checks']}
        assert not raw['additional_conditions']
        for c in raw['checks']:
            if c['decision'] != 'missing':
                continue
            fact = facts[c['fact_id']]
            if self.final_outcome == 'still_missing' and fact['source_ref'] == 51:
                continue
            mapping = BINDINGS[fact['source_ref']]
            assert set(c['missing_feature_ids']) == {f'FEAT-{n:03d}' for n in mapping}
            for n, indices in mapping.items():
                fid = f'FEAT-{n:03d}'
                for index in indices:
                    if any(b['feature_id']==fid and b['criterion_index']==index for b in c['bindings']):
                        continue
                    c['bindings'].append({'feature_id':fid, 'criterion_index':index,
                                          'criterion_quote':active[fid]['done_criteria'][index]})
            c.update(decision='covered', missing_feature_ids=[], reason='모의 최종 판정: 현재 후보의 완료 기준을 원문 조건에 연결')
        if self.final_outcome == 'bad_binding':
            c = next(c for c in raw['checks'] if c['decision']=='covered')
            c['bindings'][0]['criterion_index'] = 999
        return CompletionCoverageReview.model_validate(raw)


def run_final(case, outcome):
    model = FinalReviewSimulation(case, outcome)
    processor = SimpleNamespace(model=model, template=case.t, fields=case.t.fields)
    original = ProjectState()
    events = []
    result = ingest_initial(processor, original, case.text, 'equipment.txt',
                            budget=RecoveryBudget(), trace=lambda e,d:events.append((e,d)))
    # Same production verification recording function used by Project.persist_action.
    record_source_review(case.t, original, result)
    return SimpleNamespace(result=result, processor=processor, model=model, events=events)


def assert_verified(case, run):
    r = run.result
    assert run.model.final_phases == ['coverage','accuracy'], (r.reviews, run.model.final_phases)
    assert len(run.model.final_completion_requests) == 1, (r.reviews, run.events[-4:])
    assert not r.review_blocked and r.source_review_verified and not r.reviews, r.reviews
    assert Source(case.text).digest in r.state.documents
    assert r.state.source_review_status == 'verified'
    doc = case.t.export(r.state)
    assert [len(f['done_criteria']) for f in doc['release_scope']['features']] == [12,4,10,8,5]
    h = handoff_status(case.t,r.state)
    assert h['status'] == 'user_confirmation_required', h
    assert h['missing_technology_areas'] == ['authentication'], h
    return doc



# The original says the authentication mechanism is undecided, not that its
# selection has been explicitly deferred to implementation. Never turn that
# into an automatic deferral. Simulate a separate, explicit user decision.
DEFER = '구체적인 인증 연동 방식은 개발 단계에서 결정하며 현재 기획에서는 미정으로 남긴다.'


def confirm_deferral(case, run, *, approved=True):
    from core.planning_schema import Extraction, TurnPlan, TurnOperation, TechnologyDecision, TurnReview
    from planning_agent import build_processor
    from updates.answer_flow import process_turn
    original = run.result.state
    before = case.t.export(original)
    receipts=[]
    def plan(p):
        assert p['source_text'] == DEFER
        return TurnPlan(intent='requirements',operations=[TurnOperation(action='extend',
            path='policies.open_considerations',value=[DEFER],quotes=[DEFER])],
            technology_decisions=[TechnologyDecision(area='authentication',status='deferred',quotes=[DEFER])])
    def review(p):
        receipts.append(p)
        return TurnReview(valid=True,issues=[],reviewed_targets=p['required_review_targets'],
            technology_decision_areas=['authentication'] if approved else [],
            coverage=[{'source_ref':0,'facts':[{'description':DEFER,'disposition':'represented',
                       'targets':[{'path':'policies.open_considerations','item':None}],
                       'reason':'모의 사용자 확인에 명시된 결정 유보가 미정 사항에 반영됨'}]}])
    processor=build_processor(case.t,lambda _: Extraction(operations=[]),plan_turn=plan,review_turn=review,
                              require_semantic_audits=True,require_quality_audits=False)
    events=[]
    result=process_turn(processor,original,DEFER,request_plan_verified=True,trace=lambda e,d:events.append((e,d)))
    assert receipts
    if not approved:
        assert result.input_rejected and not result.source_review_verified
        assert result.state == original
        assert handoff_status(case.t,result.state)['status']=='user_confirmation_required'
        return result.state
    assert not result.input_rejected and result.source_review_verified and not result.reviews, (result.reviews,events[-3:])
    record_source_review(case.t,original,result)
    doc=case.t.export(result.state)
    expected=deepcopy(before)
    expected['policies']['open_considerations'].append(DEFER)
    assert doc == expected
    assert result.state.technology_decisions['authentication'].status=='deferred'
    h=handoff_status(case.t,result.state)
    assert h['status']=='ready' and h['deferred_technology_areas']==['authentication'],h
    return result.state


def _pdf_normalize(value):
    # PDF line wrapping can split a Korean word, but no visible characters
    # (including punctuation, digits and negations) may be discarded.
    return re.sub(r'\s+', '', unicodedata.normalize('NFC', value or ''))


def _assert_criteria_tables(tables, features):
    """Compare entire criterion cells per feature, not substrings of all pages.

    A blank ID at the first data row of the immediately following page is
    the continuation of a split table row. Table headers are never content.
    """
    expected = {
        f['id']: _pdf_normalize(''.join(f['done_criteria'])) for f in features
    }
    actual = {}
    current_id = None
    previous_page = None
    for page_number, rows in tables:
        assert rows, f'Empty criteria table on page {page_number}'
        for index, row in enumerate(rows):
            assert len(row) == 2, f'Invalid criteria table row on page {page_number}'
            feature_id, content = map(_pdf_normalize, row)
            if feature_id:
                assert feature_id in expected, f'Unexpected feature ID: {feature_id}'
                assert feature_id not in actual, f'Duplicate feature row: {feature_id}'
                current_id = feature_id
                actual[current_id] = content
            else:
                assert (index == 0 and current_id is not None
                        and previous_page == page_number - 1), (
                    f'Unbound criteria continuation on page {page_number}'
                )
                actual[current_id] += content
        previous_page = page_number
    assert list(actual) == list(expected), (
        f'PDF feature IDs/order: expected {list(expected)}, got {list(actual)}'
    )
    for feature_id, wanted in expected.items():
        got = actual[feature_id]
        if got != wanted:
            first = next(i for i, (a, b) in enumerate(zip_longest(wanted, got)) if a != b)
            pytest.fail(
                f'{feature_id}: PDF criteria differ at character {first}; '
                f'expected {wanted[max(0, first-15):first+50]!r}, '
                f'got {got[max(0, first-15):first+50]!r} '
                f'(expected length {len(wanted)}, actual {len(got)})'
            )


def assert_pdf_criteria(pdf, doc):
    # Geometry-aware extraction is required for this integration test. A
    # missing reader must not silently count as a successful content check.
    try:
        import pymupdf
    except ImportError:
        try:
            import fitz as pymupdf
        except ImportError:
            pytest.fail('PDF content verification requires PyMuPDF >= 1.23.0')
    tables = []
    with pymupdf.open(pdf) as pages:
        assert len(pages) > 0
        for page_number, page in enumerate(pages, 1):
            assert hasattr(page, 'find_tables'), 'Upgrade PyMuPDF for table extraction'
            for table in page.find_tables().tables:
                rows = table.extract()
                if rows and list(map(_pdf_normalize, rows[0])) == ['기능ID', '완료기준']:
                    tables.append((page_number, rows[1:]))
    _assert_criteria_tables(tables, doc['release_scope']['features'])


def assert_documents(path, doc):
    from docx import Document
    docx,pdf,review = document_paths(path)
    assert all(p.is_file() and p.stat().st_size > 0 for p in (docx,pdf,review))
    contents = Document(docx)
    text = '\n'.join([p.text for p in contents.paragraphs] +
                     [c.text for t in contents.tables for row in t.rows for c in row.cells])
    criteria = [v for f in doc['release_scope']['features'] for v in f['done_criteria']]
    assert len(criteria) == 39
    assert all(v in text for v in criteria)
    assert pdf.read_bytes().startswith(b'%PDF-')
    assert_pdf_criteria(pdf, doc)
    assert document_status(path)['status'] == 'pending'


def test_final07_final_receipts_and_real_documents(recorded,tmp_path):
    run = run_final(recorded,'success')
    assert_verified(recorded,run)
    # An unsigned or invalid technology decision must not unblock the document.
    confirm_deferral(recorded,run,approved=False)
    state = confirm_deferral(recorded,run)
    doc = recorded.t.export(state)
    path = tmp_path/'FINAL07_SIM_requirements.json'
    path.write_text(json.dumps(doc,ensure_ascii=False),encoding='utf8')
    # No graph shim: this tests the actual handoff check and document service.
    assert handoff_status(recorded.t,state)['status'] == 'ready'
    generate_document(path)
    assert_documents(path,doc)


@pytest.mark.parametrize('outcome',['review_failure','still_missing','bad_binding'])
def test_final07_final_review_rejection_keeps_handoff_blocked(recorded,outcome):
    run = run_final(recorded,outcome)
    assert run.model.final_requests
    r=run.result
    assert r.review_blocked and not r.source_review_verified and r.reviews
    assert Source(recorded.text).digest not in r.state.documents
    assert handoff_status(recorded.t,r.state)['status'] == 'verification_failed'


def test_final07_actual_document_graph_when_installed(recorded,tmp_path):
    pytest.importorskip('langgraph')
    from planning_graph import invoke_document_graph
    run = run_final(recorded,'success')
    assert_verified(recorded,run)
    state = confirm_deferral(recorded,run)
    doc = recorded.t.export(state)
    path = tmp_path/'FINAL07_GRAPH_requirements.json'
    path.write_text(json.dumps(doc,ensure_ascii=False),encoding='utf8')
    with pytest.raises(ValueError):
        invoke_document_graph(run.processor,run.result.state,path)
    assert not any(p.exists() for p in document_paths(path))
    invoke_document_graph(run.processor,state,path)
    assert_documents(path,doc)
    # Independently confirm graph blocks a verified-looking JSON when state
    # actually failed final review, and leaves the existing document intact.
    before = [p.read_bytes() for p in document_paths(path)]
    blocked=run_final(recorded,'review_failure')
    with pytest.raises(ValueError):
        invoke_document_graph(blocked.processor,blocked.result.state,path)
    assert before == [p.read_bytes() for p in document_paths(path)]


def test_pdf_criteria_split_row_preserves_exact_content():
    features = [
        {'id': 'FEAT-001', 'done_criteria': ['권한을 확인한다.', '상태를 유지한다.']},
        {'id': 'FEAT-002', 'done_criteria': ['관리자만 승인한다.']},
    ]
    _assert_criteria_tables([
        (3, [['FEAT-001', '권한을 확인한다.\n상태를 유']]),
        (4, [['', '지한다.'], ['FEAT-002', '관리자만 승인한다.']]),
    ], features)


@pytest.mark.parametrize('tables', [
    [(3, [['FEAT-001', '권한을 확인한다.'], ['FEAT-002', '관리자만 승인한다.']])],
    [(3, [['FEAT-001', '권한을 확인한다. 상태를 변경한다.'], ['FEAT-002', '관리자만 승인한다.']])],
    [(3, [['FEAT-001', '권한을 확인한다. 상태를 유지한다. 관리자만 승인한다.'], ['FEAT-002', '']])],
    [(3, [['FEAT-001', '권한을 확인한다. 상태를 유']]), (5, [['', '지한다.'], ['FEAT-002', '관리자만 승인한다.']])],
    [(3, [['FEAT-001', '권한을 확인한다. 상태를 유지한다.'], ['FEAT-001', '관리자만 승인한다.']])],
    [(3, [['FEAT-001', '권한을 확인한다. 상태를 유지한다.'], ['FEAT-002', '관리자도 승인한다.']])],
    [],
])
def test_pdf_criteria_rejects_missing_changed_or_misplaced_content(tables):
    features = [
        {'id': 'FEAT-001', 'done_criteria': ['권한을 확인한다.', '상태를 유지한다.']},
        {'id': 'FEAT-002', 'done_criteria': ['관리자만 승인한다.']},
    ]
    with pytest.raises((AssertionError, pytest.fail.Exception)):
        _assert_criteria_tables(tables, features)
