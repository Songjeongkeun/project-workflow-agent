"""Lossless rule sharing, copy-on-write, scoped rendering and persistence."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile
from io import BytesIO

import pytest

from core.rule_catalog import (pack_requirements, expand_requirements, pack_state,
                               expand_state, compact_document_view)

TEXT = '권한을 가진 담당자가 처리하면 기존 상태와 처리자 기록 및 실제 처리 완료 일시를 그대로 보존한다.'
OTHER = '권한을 가진 담당자가 처리하면 기존 상태와 처리자 기록 및 실제 처리 완료 일시를 변경한다.'


def document(text=TEXT):
    return {'overview': {'project_name': '공통 처리 서비스', 'summary': '명시된 조건'},
            'release_scope': {'features': [
                {'id': 'FEAT-001', 'name': '처리', 'behavior_and_value': text,
                 'included_in_release': True, 'done_criteria': [text]},
                {'id': 'FEAT-002', 'name': '확인', 'behavior_and_value': text,
                 'included_in_release': True, 'done_criteria': [text]}]},
            'policies': {'behavior_and_state_changes': text, 'exceptions': []},
            'data_rules': {'fields': [], 'error_and_integrity_handling': text}}


def decoded_state():
    return {'version': 1, 'cells': {
        'release_scope.features.behavior_and_value@one': {'value': TEXT, 'evidence': [{'quote': TEXT}]},
        'release_scope.features.done_criteria@one': {'value': [TEXT], 'evidence': [{'quote': TEXT}]},
        'release_scope.features.behavior_and_value@two': {'value': TEXT, 'evidence': []},
        'data_rules.fields.required@a': {'value': None, 'evidence': []}}, 'rows': {}}


@pytest.mark.parametrize('text', [TEXT, TEXT+'\n'+OTHER, TEXT+'\r\n'+OTHER,
                                    TEXT+' '+OTHER, TEXT+'  '+OTHER, TEXT+'\t'+OTHER,
                                    '[[RT-012345678901234567890123]] '+TEXT,
                                    '[[[[literal]] '+TEXT, '한도는 0.5이며 소수점과 부정을 보존한다. '+TEXT])
def test_requirements_roundtrip_exact_text_and_no_input_mutation(text):
    original = document(text); saved = deepcopy(original)
    packed = pack_requirements(original)
    assert packed['rule_texts']
    assert expand_requirements(json.loads(json.dumps(packed, ensure_ascii=False))) == saved
    assert original == saved
    assert pack_requirements(original) == packed


def test_legacy_requirements_and_state_remain_readable():
    d = document(); s = decoded_state()
    assert expand_requirements(d) == d
    assert expand_state(s) == s
    assert expand_requirements(d) is not d
    assert expand_state(s) is not s


def test_similar_conditions_are_never_merged_or_rewritten():
    d = document(); d['release_scope']['features'][1]['behavior_and_value'] = OTHER
    p = pack_requirements(d)
    assert expand_requirements(p) == d
    assert OTHER not in p['rule_texts'].values()
    projected = compact_document_view(d)
    assert projected['release_scope']['features'][1]['behavior_and_value'] == OTHER


def test_state_bindings_share_text_but_keep_separate_evidence_and_scope():
    s = decoded_state(); packed = pack_state(s)
    assert packed['format'].startswith('planning-state')
    assert len(packed['rule_texts']) == 1
    assert packed['state']['cells']['release_scope.features.behavior_and_value@one']['evidence'] == [{'quote': TEXT}]
    assert expand_state(packed) == s


def test_partial_edit_is_copy_on_write_and_keeps_other_feature():
    s = expand_state(pack_state(decoded_state()))
    s['cells']['release_scope.features.behavior_and_value@one']['value'] = OTHER
    result = expand_state(pack_state(s))
    assert result['cells']['release_scope.features.behavior_and_value@one']['value'] == OTHER
    assert result['cells']['release_scope.features.behavior_and_value@two']['value'] == TEXT
    assert result['cells']['release_scope.features.done_criteria@one']['value'] == [TEXT]


def test_removing_one_binding_preserves_shared_text_then_removes_orphan():
    s = decoded_state()
    del s['cells']['release_scope.features.behavior_and_value@two']
    assert TEXT in pack_state(s)['rule_texts'].values()
    del s['cells']['release_scope.features.done_criteria@one']
    packed = pack_state(s)
    assert 'rule_texts' not in packed
    assert expand_state(packed) == s


def test_ids_are_stable_when_unrelated_rule_added_or_rows_reordered():
    d = document(); old = pack_requirements(d)['rule_texts']
    d['release_scope']['features'].reverse()
    d['data_rules']['storage_and_management'] = OTHER
    assert pack_requirements(d)['rule_texts'] == old


@pytest.mark.parametrize('kind', ['missing', 'tampered', 'orphan', 'bad_reference', 'hash', 'unknown_version', 'reference_in_id'])
def test_corrupt_requirements_are_rejected(kind):
    p = pack_requirements(document()); rid = next(iter(p['rule_texts']))
    if kind == 'missing': p['rule_texts'].pop(rid)
    elif kind == 'tampered': p['rule_texts'][rid] = OTHER
    elif kind == 'orphan':
        p['rule_texts']['RT-'+sha256(OTHER.encode()).hexdigest()[:24]] = OTHER
    elif kind == 'bad_reference':
        p['requirements']['policies']['behavior_and_state_changes'] = {'$rule_template': '[[RT-bad]]'}
    elif kind == 'hash': p['expanded_sha256'] = '0'*64
    elif kind == 'unknown_version': p['format'] = 'planning-rule-text/999'
    else:
        p['requirements']['release_scope']['features'][0]['id'] = {'$rule_template': '[['+rid+']]'}
        # Even a coherent new digest cannot legitimize a reference in an ID.
        expanded = document(); expanded['release_scope']['features'][0]['id'] = TEXT
        p['expanded_sha256'] = sha256(json.dumps(expanded, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    with pytest.raises(ValueError): expand_requirements(p)


def test_state_rejects_reference_in_evidence_even_if_digest_matches():
    s = decoded_state(); p = pack_state(s); rid = next(iter(p['rule_texts']))
    p['state']['cells']['release_scope.features.behavior_and_value@one']['evidence'][0]['quote'] = {'$rule_template': '[['+rid+']]'}
    with pytest.raises(ValueError, match='원문 근거'): expand_state(p)


@pytest.mark.parametrize('format_name', [None, 'planning-rule-text/999'])
def test_unknown_reference_envelope_not_treated_as_legacy(format_name):
    with pytest.raises(ValueError): expand_requirements({'format': format_name, 'rule_texts': {}})


def test_render_keeps_criteria_and_points_to_correct_feature_without_cycle():
    d = document(); result = compact_document_view(d)
    one, two = result['release_scope']['features']
    assert one['done_criteria'] == two['done_criteria'] == [TEXT]
    assert '처리 완료 기준 참조' in one['behavior_and_value']
    assert '확인 완료 기준 참조' in two['behavior_and_value']
    assert '확인 완료 기준' not in one['behavior_and_value']
    assert '처리 완료 기준' not in two['behavior_and_value']
    assert d['release_scope']['features'][0]['behavior_and_value'] == TEXT


def test_global_scope_is_not_confused_with_feature_scope():
    d = document(); d['policies']['behavior_and_state_changes'] = OTHER
    v = compact_document_view(d)
    assert v['policies']['behavior_and_state_changes'] == OTHER
    assert '03 /' not in v['data_rules']['error_and_integrity_handling']


def test_render_keeps_unique_boundary_and_conditional_required():
    d = document(); suffix = ' 정확히 마감 시각에는 허용하고 그 이후에는 허용하지 않는다.'
    d['release_scope']['features'][0]['behavior_and_value'] += suffix
    d['data_rules']['fields'] = [{'name': '결과', 'required': None,
        'purpose': '완료 처리 시에만 필수이다.', 'related_features': ['FEAT-001']}]
    v = compact_document_view(d)
    assert suffix in v['release_scope']['features'][0]['behavior_and_value']
    assert v['data_rules']['fields'] == d['data_rules']['fields']


def test_document_renderer_accepts_legacy_and_catalog_with_identical_text():
    from document.planning_word import render_planning_docx
    from docx import Document
    def text(raw):
        doc = Document(BytesIO(raw))
        return [p.text for p in doc.paragraphs] + [c.text for t in doc.tables for r in t.rows for c in r.cells]
    d = document()
    assert text(render_planning_docx(d)) == text(render_planning_docx(pack_requirements(d)))
    assert any('참조' in v for v in text(render_planning_docx(d)))


def test_main_commit_restart_preserves_state_and_compatible_json(tmp_path):
    from tests.test_v1867_regression import ready_project
    from core.planning_schema import Cell
    from main import Project
    p, model = ready_project(tmp_path); s = p.read()
    for key in ['policies.behavior_and_state_changes', 'data_rules.error_and_integrity_handling']:
        s.cells[key] = Cell(value=TEXT, evidence=[])
    p._commit(s)
    stored = json.loads(p.state_path.read_text(encoding="utf-8"))
    assert stored['format'].startswith('planning-state')
    expected = p.template.export(s)
    assert json.loads(p.output_path.read_text(encoding="utf-8")) == expected
    assert expand_requirements(json.loads(p.rules_path.read_text(encoding="utf-8"))) == expected
    restarted = Project(tmp_path, 'V1867', p.template, p.processor)
    assert restarted.read().model_dump() == s.model_dump()
    prior = {path: path.read_bytes() for path in p._commit_paths().values()}
    out = restarted.chat('보관 정책과 기술 스택을 보여줘.')
    assert 'React' in out['message']
    assert all(path.read_bytes() == content for path, content in prior.items())
    model.assert_not_called()


def test_commit_failure_rolls_back_catalog_state_and_legacy_output(tmp_path):
    from tests.test_v1867_regression import ready_project
    from core.planning_schema import Cell
    from main import atomic_write
    p, _ = ready_project(tmp_path); s = p.read()
    prior = {path: path.read_bytes() for path in p._commit_paths().values()}
    s.cells['policies.behavior_and_state_changes'] = Cell(value=TEXT, evidence=[])
    def write(path, value):
        if path == p.rules_path and value != prior[p.rules_path].decode(): raise OSError('disk failure')
        return atomic_write(path, value)
    with patch('main.atomic_write', side_effect=write):
        with pytest.raises(ValueError, match='저장에 실패'): p._commit(s)
    assert all(path.read_bytes() == content for path, content in prior.items())
    assert not p.journal_path.exists()


def test_pre_upgrade_journal_recovery_supported(tmp_path):
    import base64
    from tests.test_v1867_regression import ready_project
    p, _ = ready_project(tmp_path)
    old = {k: base64.b64encode(path.read_bytes()).decode() for k, path in p._commit_paths().items() if k != 'rules'}
    p.journal_path.write_text(json.dumps({'version': 1, 'files': old, 'history': sorted(p._history_paths())}), encoding="utf-8")
    expected = p.read()
    assert expected.cells and not p.journal_path.exists()
    assert not p.rules_path.exists()


def test_shared_rule_change_requires_document_reapproval(tmp_path):
    from document.document_flow import generate_document, approve_document, document_status
    p = tmp_path/'CASE_requirements.json'; d = document()
    p.write_text(json.dumps(pack_requirements(d), ensure_ascii=False), encoding="utf-8")
    with patch('document.document_flow.convert_docx_to_pdf', return_value=b'%PDF-test'):
        generate_document(p); approve_document(p)
        assert document_status(p)['status'] == 'approved'
        d['release_scope']['features'][0]['done_criteria'] = [OTHER]
        p.write_text(json.dumps(pack_requirements(d), ensure_ascii=False), encoding="utf-8")
        assert document_status(p)['status'] == 'stale'
        with pytest.raises(ValueError): approve_document(p)
        generate_document(p)
        assert document_status(p)['status'] == 'pending'


def test_broken_catalog_generation_keeps_previous_approved_documents(tmp_path):
    from document.document_flow import generate_document, approve_document, document_paths
    p = tmp_path/'CASE_requirements.json'; d = pack_requirements(document())
    p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    with patch('document.document_flow.convert_docx_to_pdf', return_value=b'%PDF-test'):
        generate_document(p); approve_document(p)
        old = {f: f.read_bytes() for f in document_paths(p)}
        d['rule_texts'].clear(); p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        with pytest.raises(ValueError): generate_document(p)
        assert all(f.read_bytes() == content for f, content in old.items())


def test_placement_policy_reaches_extract_review_and_update_model_calls():
    from core.object_contract import EXTRACT_PROMPT, CORRECT_PROMPT, SEMANTIC_INDEXED_CORRECT_PROMPT
    from extraction.semantic_reviewer import REVIEW_PROMPT, REVIEW_PROMPTS
    from core.requirement_semantics import RULE_PLACEMENT_POLICY
    from planning_agent import ClaudeExtractor
    from core.planning_schema import TurnPlan, TurnReview
    for p in [EXTRACT_PROMPT, CORRECT_PROMPT, SEMANTIC_INDEXED_CORRECT_PROMPT, REVIEW_PROMPT, *REVIEW_PROMPTS.values()]:
        assert RULE_PLACEMENT_POLICY in p
    model = ClaudeExtractor.__new__(ClaudeExtractor)
    with patch.object(model, 'request', return_value=None) as req:
        model.plan_turn({})
        assert RULE_PLACEMENT_POLICY in req.call_args.args[1]
        model.review_turn({'source_text': '', 'required_review_targets': []})
        assert RULE_PLACEMENT_POLICY in req.call_args.args[1]


def test_short_repetitions_are_not_replaced_by_longer_section_links():
    d = document(); phrase = '검색할 수 있다.'
    for row in d['release_scope']['features']:
        row['behavior_and_value'] = phrase; row['done_criteria'] = [phrase]
    assert compact_document_view(d) == d


def test_same_text_with_different_feature_scopes_never_crosslinks():
    d = document(); d['release_scope']['features'][1]['done_criteria'] = []
    view = compact_document_view(d)
    assert view['release_scope']['features'][1]['behavior_and_value'] == TEXT
    assert '처리 완료 기준 참조' in view['release_scope']['features'][0]['behavior_and_value']


def test_feature_deletion_has_no_orphan_in_regenerated_catalog():
    d = document(); d['release_scope']['features'].pop(0)
    d['policies']['behavior_and_state_changes'] = None
    d['data_rules']['error_and_integrity_handling'] = None
    packed = pack_requirements(d)
    assert expand_requirements(packed) == d
    assert len(expand_requirements(packed)['release_scope']['features']) == 1


def test_mixed_text_fuzz_roundtrip_preserves_every_character():
    import random
    rng = random.Random(1879)
    tokens = ['[[', ']]', '[[[[', '\r\n', '\n', '\t', '  ', '0.5', '한국어', '🙂', 'not', '。', '. ', '!? ']
    for _ in range(150):
        fragment = ''.join(rng.choice(tokens) for _ in range(40))
        d = document(TEXT + '\n' + fragment + '\n' + TEXT)
        assert expand_requirements(pack_requirements(d)) == d


@pytest.mark.parametrize('change', ['id', 'digest', 'version', 'orphan'])
def test_bad_state_catalog_is_rejected(change):
    p = pack_state(decoded_state()); rid = next(iter(p['rule_texts']))
    if change == 'id': p['rule_texts'][rid] = OTHER
    elif change == 'digest': p['expanded_sha256'] = '0'*64
    elif change == 'version': p['format'] += '-future'
    else: p['rule_texts']['RT-'+sha256(OTHER.encode()).hexdigest()[:24]] = OTHER
    with pytest.raises(ValueError): expand_state(p)


def test_state_upgrade_on_commit_does_not_change_approved_document(tmp_path):
    from tests.test_v1867_regression import ready_project
    from core.planning_schema import Cell
    from main import Project
    from document.document_flow import document_status, document_paths
    p, _ = ready_project(tmp_path); s = p.read()
    for key in ['policies.behavior_and_state_changes', 'data_rules.error_and_integrity_handling']:
        s.cells[key] = Cell(value=TEXT, evidence=[])
    p._commit(s)
    # Actual legacy state, identical requirements, approved legacy artifacts.
    p.state_path.write_text(s.model_dump_json(indent=2)+'\n', encoding="utf-8")
    from document.document_flow import generate_document
    with patch("document.document_flow.convert_docx_to_pdf", return_value=b"%PDF-test"):
        generate_document(p.output_path)
    from document.document_flow import approve_document
    approve_document(p.output_path)
    prior = {f: f.read_bytes() for f in [p.output_path, *document_paths(p.output_path)]}
    p._commit(p.read())
    assert json.loads(p.state_path.read_text(encoding="utf-8"))['format'].startswith('planning-state')
    assert document_status(p.output_path)['status'] == 'approved'
    assert all(f.read_bytes() == content for f, content in prior.items())


def test_renderer_still_accepts_mapping_and_raises_document_error():
    from types import MappingProxyType
    from document.planning_word import render_planning_docx, PlanningDocumentError
    assert render_planning_docx(MappingProxyType(document())).startswith(b'PK')
    with pytest.raises(PlanningDocumentError): render_planning_docx([])


@pytest.mark.parametrize('cells', [[], None, {'bad': None}])
def test_malformed_state_cells_fail_with_validation_error(cells):
    s = decoded_state(); s['cells'] = cells
    with pytest.raises(ValueError): pack_state(s)
