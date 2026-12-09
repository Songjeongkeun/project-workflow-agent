"""FINAL08 decoded extraction and finding records, exercised at their own boundaries."""
import json

import pytest

from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState
from extraction.semantic_evidence import (
    apply_explicit_data_links, changed_explicit_data_links, explicit_data_links,
)
from extraction.semantic_reviewer import SemanticReviewer
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import StructuredDraft, StructuredVerdict
from tests.test_initial_resume import ROOT, Template, Client, response, fake_graph, project_at, first_response, review_response, filled, upload

LINK = 'data_rules.fields.related_features'


@pytest.fixture
def recorded():
    data = json.loads((ROOT / 'tests/fixtures/gpt_final08_explicit_links.json').read_text(encoding='utf-8'))
    template = Template(ROOT / 'templates/planning-template.json')
    return data, template


def test_recorded_link_inference_is_disproved_without_cancelling_completion_findings(recorded):
    data, template = recorded
    source = Source(data['source'])
    segments = review_segments(source.text)
    base = ProjectState()
    _, report = inspect_candidate(template, base, StructuredDraft.model_validate(data['draft']), source, 0, len(source.text))
    assert not report.problems
    links = explicit_data_links(report.normalized, source.text, segments)
    assert len(links) == 6
    draft = apply_explicit_data_links(report.normalized, links)
    candidate, report = inspect_candidate(template, base, draft, source, 0, len(source.text))
    assert not report.problems
    draft = report.normalized
    reviewer = SemanticReviewer(object(), template, template.fields, source.text, 0, {}, RecoveryBudget(), None)
    reviewer.explicit_links = links
    verdict = StructuredVerdict(valid=False, issues=data['issues'])
    checked = reviewer.reconcile_explicit_links(verdict, candidate, draft)
    discarded = [i for i in verdict.issues if i not in checked.issues]
    assert {t.local_key for i in discarded for t in i.targets} == {'장비 코드', '사용 시작 일시', '사용 종료 일시'}
    assert checked.issues and not checked.valid
    assert [i for i in verdict.issues if all(t.path != LINK for t in i.targets)] == checked.issues
    for key, (feature_keys, _, quote) in links.items():
        row = next(rid for rid, row in candidate.state.rows.items() if row.label == key)
        cell = candidate.state.cells[f'{LINK}@{row}']
        assert cell.evidence[0].quote == quote
        assert cell.evidence[0].quote.startswith(f'데이터 항목: {key}')
        ids = {candidate.state.public_ids[rid] for rid, row in candidate.state.rows.items()
               if row.path == 'release_scope.features' and row.label in feature_keys}
        assert set(cell.value) == ids
    mutated = draft.model_copy(deep=True)
    next(f for f in mutated.fields if f.path == LINK and f.local_key == '사용 시작 일시').feature_keys.append('예약 내역 조회')
    assert changed_explicit_data_links(draft, mutated, links) == [(LINK, '사용 시작 일시')]


def test_unrecognized_or_incomplete_source_does_not_make_exact_claim(recorded):
    data, _ = recorded
    draft = StructuredDraft.model_validate(data['draft'])
    text = '직원이 장비를 조회한다.'
    assert explicit_data_links(draft, text, review_segments(text)) == {}
    text = data['source'].replace('관련 기능: 장비 예약 신청, 예약 승인', '관련 기능: 장비 예약 신청, 확인이 필요한 기능')
    links = explicit_data_links(draft, text, review_segments(text))
    assert '사용 시작 일시' not in links and '사용 종료 일시' not in links


def test_terminal_semantic_failure_retries_from_registered_source_without_replaying_bad_receipt(tmp_path, monkeypatch):
    checks = []
    fake_graph(monkeypatch, validated=checks)
    root = tmp_path / 'project'
    original_client = Client(first_response(), response(
        '{"valid":false,"issues":[{"kind":"missing","description":"추가 검증 필요"}]}'))
    project = project_at(root, original_client)
    result = project.turn(upload(tmp_path, filled()))
    assert '/retry-initial' in result
    assert project.read().source_review_status == 'failed'
    assert project.initial_resume_path.exists()
    input_history = project.input_path.read_bytes()
    new_client = Client(first_response(), review_response())
    reopened = project_at(root, new_client)
    assert reopened.turn('/retry-initial') == '분석 성공'
    assert reopened.read().source_review_status == 'verified'
    assert reopened.input_path.read_bytes() == input_history
    assert checks == [False, True]
    assert len(new_client.calls) == 2
    assert not reopened.initial_resume_path.exists()
    assert reopened.initial_resume_path.with_suffix('.attempt-1.usage.json').exists()


def test_gpt_initial_pipeline_preserves_explicit_links_when_independent_review_fails(recorded, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from core.model_runtime import ModelError
    from extraction.structured_initial import ingest_initial
    from providers.gpt.adapter import GPTExtractor

    data, template = recorded

    class RecordedExtraction(GPTExtractor):
        def structured_extract(self, payload):
            return StructuredDraft(fields=[row for row in data['draft']['fields']
                                           if row['path'] in payload['fields']])

    def fail_review(reviewer, candidate, draft, **kwargs):
        assert len(reviewer.explicit_links) == 6
        assert reviewer.scoped_request(candidate, draft)['explicit_data_link_policy']
        raise ModelError('simulated independent review failure', kind='request_rejected')

    monkeypatch.setattr(SemanticReviewer, 'full_review', fail_review)
    project = project_at(tmp_path / 'project', Client())
    project.register_initial_document(upload(tmp_path, data['source']))
    state = project.read()
    processor = SimpleNamespace(model=RecordedExtraction(), template=template, fields=template.fields)
    result = ingest_initial(processor, state, data['source'], 'registered.txt')
    assert result.review_blocked and not result.source_review_verified
    assert Source(data['source']).digest not in result.state.documents
    document = template.export(result.state)
    labels = {f['id']: f['name'] for f in document['release_scope']['features']}
    field = next(f for f in document['data_rules']['fields'] if f['name'] == '사용 시작 일시')
    assert [labels[fid] for fid in field['related_features']] == ['장비 예약 신청', '예약 승인']
