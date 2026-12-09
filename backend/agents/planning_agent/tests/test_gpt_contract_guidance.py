"""Replay the actual RESTORE01 contract failures, not a fabricated API success."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from core.model_runtime import ModelError
from core.object_contract import typed_contract, to_patch
from core.planning_logic import Source, review_segments
from core.planning_schema import IDENTITIES, ProjectState, Template
from core.semantic_transport import expand_semantic_payload
from extraction.structured_candidate import apply_patch, inspect_candidate
from extraction.structured_contracts import (
    StructuredDraft, StructuredPatch, IssueAuditVerdict, RecheckVerdict,
    SemanticIssue, issue_id,
)
from extraction.semantic_correction import actual_changes
from extraction.semantic_validator import assessment_errors
from providers.gpt.contract_guidance import guide_request, eligible_evidence_ids
from providers.gpt.request_transport import LEDGER_FORMAT, expand_accuracy_ledger
from providers.gpt.runtime import GPTRuntime, GPTSettings
from providers.gpt.schema_adapter import prepare_contract_schema, prepare_schema
from tests.test_gpt_runtime import Client, response

ROOT = Path(__file__).resolve().parents[1]
C = 'release_scope.features.done_criteria'


@pytest.fixture(scope='module')
def replay():
    f = json.loads((ROOT/'tests/fixtures/gpt_restore_contract_replay.json').read_text(encoding='utf8'))
    source = Source(json.loads((ROOT/'tests/fixtures/gpt_mixed_progress_v7_replay.json').read_text(encoding='utf8'))['source'])
    assert source.digest == f['source_sha256']
    t = Template(ROOT/'templates/planning-template.json')
    base = ProjectState()
    old, report = inspect_candidate(t, base, StructuredDraft.model_validate(f['initial']), source, 0, len(source.text))
    assert not report.issues
    before = report.normalized
    new, report = inspect_candidate(t, base, apply_patch(before, StructuredPatch.model_validate(f['patch'])), source, 0, len(source.text))
    assert not report.issues
    after = report.normalized
    assert actual_changes(before, after) == f['changes']
    return f, source, t, old, before, new, after


def decode(call):
    text = call['input'][1]['content']
    wire = json.loads(text.split('\n',1)[1].rsplit('\n',1)[0])
    if wire.get('transport_format') == LEDGER_FORMAT:
        return expand_accuracy_ledger(wire)
    return expand_semantic_payload(wire)


def test_recorded_candidate_really_retains_every_approval_criterion(replay):
    f, source, t, old, before, new, after = replay
    a = next(c for c in f['changes'] if c['local_key']=='예약 승인' and c['path']==C)
    assert len(a['before']['value']) == 4 and len(a['after']['value']) == 11
    assert a['after']['value'][:4] == a['before']['value']
    approval = next(x for x in t.export(new.state)['release_scope']['features'] if x['name']=='예약 승인')
    assert approval['done_criteria'] == a['after']['value']
    recorded = RecheckVerdict.model_validate(f['recheck'])
    assert next(c for c in recorded.change_checks if c.local_key=='예약 승인').status=='unsupported'


@pytest.mark.parametrize('mode',['auto','guided'])
def test_actual_recheck_wire_provides_exact_positions_without_rewriting_verdict(replay,mode):
    f, source, t, old, before, new, after = replay
    payload = {'review_phase':'recheck','previous_changes':f['changes'],
        'candidate_json':t.export(new.state),'current_draft':[x.model_dump(mode='json') for x in after.fields],
        'source_segments':[{'index':i,'text':v} for i,v in enumerate(review_segments(source.text))]}
    saved = deepcopy(payload)
    client = Client(response(json.dumps(f['recheck'],ensure_ascii=False)))
    actual = GPTRuntime(GPTSettings(schema_mode=mode),client=client).request(payload,'system','task',RecheckVerdict,review=True)
    wire = decode(client.calls[0]); facts = wire.pop('gpt_exact_list_changes')
    assert wire == payload == saved
    a = next(c for c in facts if c['path']==C and c['local_key']=='예약 승인')
    assert a['preserved_pairs']==[[0,0],[1,1],[2,2],[3,3]]
    assert a['removed_before_indices']==[] and a['added_after_indices']==list(range(4,11))
    assert len(client.calls)==1 and actual == RecheckVerdict.model_validate(f['recheck'])
    assert '의미적 정확성' in client.calls[0]['input'][0]['content']


@pytest.mark.parametrize('before,after,pairs,removed,added',[
    (['A','B'],['A','B','C'],[[0,0],[1,1]],[],[2]),
    (['A','B'],['B'],[[1,0]],[0],[]),
    (['A','A','B'],['B','A'],[[0,1],[2,0]],[1],[]),
    (['A'],['A 변경'],[],[0],[0]),
    (['A','B'],['B','A'],[[0,1],[1,0]],[],[]),
    ([],['A'],[],[],[0]),
    (['A'],[],[],[0],[]),
])
def test_list_difference_is_literal_and_counts_duplicates(before,after,pairs,removed,added):
    p={'review_phase':'recheck','previous_changes':[{'path':C,'local_key':'x',
        'before':{'path':C,'local_key':'x','value':before},'after':{'path':C,'local_key':'x','value':after}}]}
    wire,_=guide_request(p,'task','RecheckVerdict',review=True)
    c=wire['gpt_exact_list_changes'][0]
    assert (c['preserved_pairs'],c['removed_before_indices'],c['added_after_indices'])==(pairs,removed,added)


@pytest.mark.parametrize('after',[None,{'path':'wrong','local_key':'x','value':['A']},{'path':C,'local_key':'x','value':'A'},{'path':C,'local_key':'x','value':[True]}])
def test_malformed_or_nonlist_diff_is_not_claimed_preserved(after):
    p={'review_phase':'recheck','previous_changes':[{'path':C,'local_key':'x',
        'before':{'path':C,'local_key':'x','value':['A']},'after':after}]}
    wire,_=guide_request(p,'task','RecheckVerdict',review=True)
    assert wire is p and 'gpt_exact_list_changes' not in wire


def test_actual_assessment_failures_are_not_eligible_for_current_evidence(replay):
    f,source,t,old,before,new,after=replay
    issues=[SemanticIssue.model_validate({k:v for k,v in i.items() if k != 'issue_id'}) for i in f['proposed_issues']]
    allowed=eligible_evidence_ids(f['proposed_issues'])
    assert allowed
    for r in f['assessments']:
        parsed=IssueAuditVerdict.model_validate(r)
        assert 'semantic_assessment_unexpected_current_evidence' in assessment_errors(parsed,issues,source.text,t,before,old.state)
        mixed=[a for a in parsed.assessments if a.current_evidence and a.issue_id not in allowed]
        assert mixed
        assert all(a.issue_id not in allowed for a in mixed)
    assert all(issue_id(i) in {j['issue_id'] for j in f['proposed_issues']} for i in issues)


def test_native_schema_requires_existing_scope_without_changing_local_contract(replay):
    f,*_=replay
    p={'review_phase':'adjudicate','proposed_issues':f['proposed_issues']}
    original=IssueAuditVerdict.model_json_schema()
    plan=prepare_contract_schema(IssueAuditVerdict,payload=p)
    assert plan.reason=='issue_audit_current_evidence_scope' and plan.native is not None
    assert plan.original==prepare_schema(original).original
    assert IssueAuditVerdict.model_json_schema()==original
    branches=plan.native['$defs']['IssueAssessment']['anyOf']
    eligible=set(eligible_evidence_ids(p['proposed_issues']))
    for issue in p['proposed_issues']:
        for decision in ('confirmed','rejected','uncertain'):
            iid=issue['issue_id']
            matches=[b for b in branches if iid in b['properties']['issue_id']['enum'] and decision in b['properties']['decision']['enum']]
            assert len(matches)==1
            b=matches[0]
            assert set(b['required'])==set(b['properties']) and b['additionalProperties'] is False
            assert (b['properties']['current_evidence'].get('maxItems')!=0)==(iid in eligible and decision=='confirmed')
    assert prepare_contract_schema(IssueAuditVerdict,'guided',payload=p)==prepare_schema(original,'guided')


@pytest.mark.parametrize('mode',['auto','guided'])
def test_assessment_wire_and_local_response_remain_distinct(replay,mode):
    f,*_=replay
    p={'review_phase':'adjudicate','proposed_issues':f['proposed_issues']}
    client=Client(response(json.dumps(f['assessments'][0],ensure_ascii=False)))
    r=GPTRuntime(GPTSettings(schema_mode=mode),client=client).request(p,'system','task',IssueAuditVerdict,review=True)
    assert len(client.calls)==1
    wire=decode(client.calls[0]); ids=wire.pop('gpt_current_evidence_eligible_issue_ids')
    assert ids==eligible_evidence_ids(p['proposed_issues']) and wire==p
    assert r==IssueAuditVerdict.model_validate(f['assessments'][0])
    # The fake endpoint intentionally returns a forbidden response; the real
    # common validator, not a test-only normalization, remains responsible.
    assert 'current_evidence=[]' in client.calls[0]['input'][0]['content']
    assert client.calls[0]['text']['format']['type']==('json_schema' if mode=='auto' else 'json_object')


def test_patch_wire_guidance_preserves_original_contract_and_actual_duplicate(replay):
    f,source,t,old,before,new,after=replay
    _,schema=typed_contract(t.fields,IDENTITIES,indexed=True)
    p={'repair_kind':'semantic','repair_targets':[{'path':C,'local_key':'장비 예약 신청','action':'upsert'}]}
    client=Client(response(json.dumps(f['raw_patch_duplicate'],ensure_ascii=False)))
    raw=GPTRuntime(client=client).request(p,'system','task',schema)
    assert raw==schema.model_validate(f['raw_patch_duplicate']) and len(client.calls)==1
    sys=client.calls[0]['input'][0]['content']
    assert '동일 field는 응답 전체에서 최대 한 번' in sys and 'mode=append' in sys
    assert decode(client.calls[0])==p
    patch=to_patch(raw,before,source_text=source.text)
    dups=[x for x in patch.upsert if x.path==C and x.local_key=='장비 예약 신청']
    assert len(dups)==2 and dups[0].value!=dups[1].value
    with pytest.raises(ValueError,match='conflicting_patch_updates'):
        apply_patch(before,patch)


@pytest.mark.parametrize('contract,review,kind',[
    ('InitialSlotResponse',False,'semantic'),('InitialTypedPatch',False,'structure'),
    ('TurnReview',True,'semantic'),('IssueAuditVerdict',False,'semantic'),
])
def test_unrelated_contracts_are_unchanged(contract,review,kind):
    p={'repair_kind':kind}
    assert guide_request(p,'task',contract,review=review)==(p,'task')


def test_invalid_issue_ids_never_define_a_new_native_scope():
    p={'review_phase':'adjudicate','proposed_issues':[{'issue_id':'a'},{'issue_id':'a'}]}
    assert eligible_evidence_ids(p['proposed_issues']) is None
    assert prepare_contract_schema(IssueAuditVerdict,payload=p)==prepare_contract_schema(IssueAuditVerdict)
