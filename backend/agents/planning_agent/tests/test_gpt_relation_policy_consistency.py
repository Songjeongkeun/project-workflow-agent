"""Check real CLEANUP01 failure receipts and the GPT-only business instruction.

These tests replay recorded responses, not a simulated model's reasoning. They
prove the same business rule reaches both wire requests and that the actual
old contradictory responses are not silently rewritten or approved.
"""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import IDENTITIES, ProjectState, Template
from extraction.semantic_correction import actual_changes
from extraction.semantic_reviewer import (SemanticReviewer, accuracy_errors,
    coverage_ledger, semantic_review_contract)
from extraction.semantic_validator import field_audit_errors
from extraction.structured_candidate import apply_patch, inspect_candidate
from extraction.structured_contracts import (AccuracyVerdict, CoverageVerdict,
    IssueAuditVerdict, RecheckVerdict, StructuredDraft, StructuredPatch, issue_records)
from providers.gpt.contract_guidance import _RELATION_POLICY, guide_request
from providers.gpt.runtime import GPTRuntime, GPTSettings
from providers.common.prompts import system_prompt
from tests.test_gpt_contract_guidance import decode
from tests.test_gpt_runtime import Client, response

ROOT = Path(__file__).resolve().parents[1]
PATH = 'data_rules.fields.related_features'


@pytest.fixture(scope='module')
def record():
    f = json.loads((ROOT/'tests/fixtures/gpt_cleanup01_relation_conflict_replay.json').read_text(encoding='utf8'))
    source = Source(json.loads((ROOT/'tests/fixtures/gpt_semantic_progress_v6_replay.json').read_text(encoding='utf8'))['source'])
    assert source.digest == f['source_sha256']
    template = Template(ROOT/'templates/planning-template.json')
    base = ProjectState()
    old, first = inspect_candidate(template, base, StructuredDraft.model_validate(f['initial']), source, 0, len(source.text))
    assert not first.issues
    new, second = inspect_candidate(template, base, apply_patch(first.normalized, StructuredPatch.model_validate(f['patch'])), source, 0, len(source.text))
    assert not second.issues and actual_changes(first.normalized, second.normalized) == f['changes']
    return f, source, template, old, first.normalized, new, second.normalized


def test_recorded_conflict_is_real_and_source_has_distinct_rows(record):
    f, source, template, old, first, new, second = record
    seg = review_segments(source.text)
    change = next(c for c in f['changes'] if c['path'] == PATH and c['local_key'] == '신청자 사번')
    assert change['before']['feature_keys'] == ['장비 예약 신청', '예약 신청 취소', '예약 내역 조회']
    assert set(change['after']['feature_keys']) - set(change['before']['feature_keys']) == {'예약 승인', '예약 반려'}
    original, final = [AccuracyVerdict.model_validate(x) for x in f['accuracy']]
    added = next(i for i in original.issues if i.kind == 'relation')
    assert added.source_indices == [87, 91] and seg[87].startswith('표시 정보:')
    assert seg[91] == '관련 기능: 예약 승인, 예약 반려, 예약 내역 조회'
    assert seg[150] == '관련 기능: 장비 예약 신청, 예약 신청 취소, 예약 내역 조회'
    assert seg[145] == '데이터 항목: 신청자 사번'
    assert final.issues[0].kind == 'unsupported' and final.issues[0].targets == added.targets
    assessment = IssueAuditVerdict.model_validate(f['adjudication'])
    assert any(a.decision == 'confirmed' and a.source_indices == [87,91] for a in assessment.assessments)
    assert RecheckVerdict.model_validate(f['recheck']).valid
    assert sum(len(x['done_criteria']) for x in template.export(old.state)['release_scope']['features']) == 10
    assert sum(len(x['done_criteria']) for x in template.export(new.state)['release_scope']['features']) == 60
    for index, candidate, draft, verdict in [(0,old,first,original),(1,new,second,final)]:
        coverage = CoverageVerdict.model_validate(f['coverage'][index])
        assert not accuracy_errors(verdict, coverage, source.text, template, draft, candidate.state)
        assert not field_audit_errors(verdict, draft, template, candidate.state)


@pytest.mark.parametrize('mode',['auto','guided'])
def test_initial_and_final_actual_runtime_receive_same_policy_without_rewriting(record,mode):
    f, source, template, old, first, new, second = record
    client = Client(*(response(json.dumps(v,ensure_ascii=False)) for v in f['accuracy']))
    runtime = GPTRuntime(GPTSettings('gpt-6-luna',schema_mode=mode),client=client)
    reviewer = SemanticReviewer(None, template, template.fields, source.text, 0,
        {'previous_context':'','identities':IDENTITIES},RecoveryBudget(5),None)
    reviewer.field_audit_required = True
    previous = AccuracyVerdict.model_validate(f['accuracy'][0]).issues
    task, schema = semantic_review_contract('accuracy',True)
    for i,candidate,draft in [(0,old,first),(1,new,second)]:
        coverage = CoverageVerdict.model_validate(f['coverage'][i])
        payload = dict(reviewer.scoped_request(candidate,draft,
            f['changes'] if i else [],previous if i else []),review_phase='accuracy',
            verification_kind='final' if i else 'initial',field_audit_required=True,
            missing_issues=issue_records(coverage.issues),coverage_ledger=coverage_ledger(coverage))
        saved = deepcopy(payload)
        actual = runtime.request(payload,system_prompt(),task,schema,review=True)
        assert actual == AccuracyVerdict.model_validate(f['accuracy'][i])
        assert payload == saved and decode(client.calls[-1]) == saved
        sys = client.calls[-1]['input'][0]['content']
        assert sys.count(_RELATION_POLICY) == 1
        assert ('이전 오류 ID는 현재 missing_issues에도' in sys) == bool(i)
    assert len(client.calls)==2


@pytest.mark.parametrize('contract,phase,extra',[
    ('CoverageReadResponse','coverage',{}),('CoverageVerdict','combined',{}),
    ('AccuracyVerdict','accuracy',{'verification_kind':'initial','missing_issues':[]}),
    ('AccuracyVerdict','accuracy',{'verification_kind':'final','missing_issues':[]}),
    ('IssueAuditVerdict','adjudicate',{'proposed_issues':[{'issue_id':'a'}]}),
    ('IssueAuditVerdict','adjudicate',{'proposed_issues':[]}),
    ('RecheckVerdict','recheck',{'exact_list_changes':[{'path':'x'}]}),
    ('RecheckVerdict','recheck',{}),
])
def test_same_relation_policy_for_existing_review_paths(contract,phase,extra):
    p=dict(review_phase=phase,**extra);saved=deepcopy(p)
    wire,prompt=guide_request(p,'task',contract,review=True)
    assert p==saved and all(wire[k]==v for k,v in p.items())
    assert prompt.count(_RELATION_POLICY)==1
    assert '기능별 데이터 사용 근거가 별도로 있을 때' in prompt
    assert '실제 누락만 기존 relation 계약으로 보고' in prompt
    assert '앞선 오류 판정이나 교정 요청 자체는 새로운 원문 근거가 아니다' in prompt


def test_correction_shares_policy_without_new_permissions():
    payload={'repair_kind':'semantic','repair_targets':[{'path':PATH,'action':'upsert','local_key':'some field'}]}
    saved=deepcopy(payload)
    wire,prompt=guide_request(payload,'task','InitialTypedPatch',review=False)
    assert wire is payload and wire==saved and prompt.count(_RELATION_POLICY)==1
    assert '권한 밖의 필드는 반환하지 않는다' in prompt
    assert guide_request(payload,'task','InitialSlotResponse',review=False)==(payload,'task')


def test_other_provider_prompts_and_contracts_are_not_modified():
    from providers.claude.adapter import ClaudeExtractor
    from providers.gemini.adapter import GeminiExtractor
    from types import SimpleNamespace
    for cls in (ClaudeExtractor,GeminiExtractor):
        captured=[]
        m=cls.__new__(cls)
        m.runtime=SimpleNamespace(request=lambda *args,**kwargs:captured.append((args,kwargs)))
        payload={'review_phase':'accuracy','verification_kind':'final'}
        task,schema=semantic_review_contract('accuracy',True)
        m.structured_review(payload)
        assert len(captured)==1
        assert captured[0][0][:4] == (payload, system_prompt(), task, schema)
        assert _RELATION_POLICY not in captured[0][0][2]
