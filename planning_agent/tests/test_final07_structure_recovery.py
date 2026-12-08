"""Actual FINAL07 decoded replies. Stop when a changed path requires a new reply."""
import json
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.model_runtime import ModelError, RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState, Template
from extraction.completion_coverage import CompletionInventory, CompletionCoverageReview, condition_records
from extraction.semantic_reviewer import REVIEW_SCHEMAS
from extraction.structured_initial import ingest_initial
from extraction.structured_contracts import StructuredDraft, StructuredPatch

ROOT = Path(__file__).resolve().parents[1]
C = 'release_scope.features.done_criteria'


@pytest.fixture(scope='module')
def recorded():
    f = json.loads((ROOT/'tests/fixtures/gpt_final07_recovery_replay.json').read_text(encoding='utf8'))
    assert sha256(f['source'].encode()).hexdigest() == f['source_sha256']
    t = Template(ROOT/'templates/planning-template.json')
    return SimpleNamespace(f=f, text=f['source'], t=t, segments=review_segments(f['source']))


class Replay:
    supports_partitioned_initial = True
    supports_scoped_semantic_review = True
    supports_field_semantic_audit = True
    supports_completion_coverage = True
    supports_completion_binding_audit = False
    supports_separate_review_recovery = True

    def __init__(self, x, independent):
        self.x = x
        self.supports_independent_semantic_recovery = independent
        self.pending = list(x.f['replies'])
        self.calls = []
        self.unrecorded = []
        self.rechecks = []

    def pop(self, stage, schema):
        self.calls.append(stage)
        assert self.pending and self.pending[0]['stage'] == stage, (stage, self.pending[0]['stage'] if self.pending else None)
        return schema.model_validate(self.pending.pop(0)['response'])

    def structured_extract(self, p):
        self.calls.append('extract_'+p['extraction_part'])
        return StructuredDraft.model_validate({'fields':[f for f in self.x.f['initial']['fields'] if f['path'] in p['fields']]})

    def completion_inventory(self, p):
        return self.pop('inventory', CompletionInventory)

    def review_completion_coverage(self,p):
        return self.pop('completion',CompletionCoverageReview)

    def structured_correct(self,p):
        if self.supports_independent_semantic_recovery and self.unrecorded:
            raise ModelError('no recorded response for changed correction scope',kind='request_rejected')
        return self.pop('correct',StructuredPatch)

    def structured_review(self,p):
        stage=p['review_phase']
        if stage=='recheck':
            self.rechecks.append(deepcopy(p))
            if self.supports_independent_semantic_recovery and len(self.rechecks)>1:
                # Repeated response on the exact original candidate is an explicit
                # simulation, not a second historical response. Never replay a
                # historical response on a different candidate.
                if p['previous_changes']==self.rechecks[0]['previous_changes']:
                    self.calls.append('simulated_repeat_recheck')
                    return REVIEW_SCHEMAS[stage].model_validate(self.x.f['replies'][7]['response'])
                self.unrecorded.append(deepcopy(p))
                raise ModelError('no recorded response for changed review candidate',kind='request_rejected')
        return self.pop(stage,REVIEW_SCHEMAS[stage])


def run(x, independent):
    budget, events = RecoveryBudget(), []
    model=Replay(x, independent)
    result=ingest_initial(SimpleNamespace(model=model,template=x.t,fields=x.t.fields), ProjectState(),x.text,
                          'equipment.txt',budget=budget,trace=lambda e,d:events.append((e,d)))
    return SimpleNamespace(model=model,result=result,budget=budget,events=events)


def test_legacy_final07_reproduces_actual_saved_result(recorded):
    r=run(recorded,False)
    assert not r.model.pending
    assert recorded.t.export(r.result.state)==recorded.f['old_final']
    assert r.result.review_blocked and len(r.result.reviews)==32
    assert r.budget.remaining==0


def test_final07_independent_partial_candidate_requires_fresh_review(recorded):
    r=run(recorded,True)
    assert r.result.review_blocked
    assert not r.result.source_review_verified
    assert Source(recorded.text).digest not in r.result.state.documents
    # The original full candidate was recreated with the same recorded changes.
    assert r.model.rechecks[0]['previous_changes']==recorded.f['first_changes']
    assert r.model.unrecorded, r.model.calls
    partial=r.model.unrecorded[0]['previous_changes']
    # The four supported criterion changes must reach independent review.
    # The disputed view criterion list is withheld rather than guessed from a paraphrase.
    expected=[c for c in recorded.f['first_changes'] if not (c['path']==C and c['local_key']=='예약 내역 조회')]
    assert partial==expected
    # Independent verification is still mandatory; a missing recording is not success.
    assert sum(len(f['done_criteria']) for f in recorded.t.export(r.result.state)['release_scope']['features'])==16
    assert r.budget.remaining>0


class PartialAcceptanceReplay(Replay):
    """Historical prefix; simulate ONLY the independent review of the changed candidate."""
    def structured_review(self,p):
        if p['review_phase']=='recheck' and len(self.rechecks)>1 and p['previous_changes']!=self.rechecks[0]['previous_changes']:
            self.rechecks.append(deepcopy(p))
            self.unrecorded.append(deepcopy(p))
            raw=deepcopy(self.x.f['replies'][7]['response'])
            changed={(c['path'],c['local_key']) for c in p['previous_changes']}
            raw['change_checks']=[c for c in raw['change_checks'] if (c['path'],c['local_key']) in changed]
            raw['issues']=[]
            raw['valid']=True
            scope={r['issue_id']:r for r in p['recheck_change_scope']}
            for c in raw['issue_checks']:
                s=scope[c['issue_id']]
                if not s['resolved_allowed_by_change'] or any(l.get('item')=='R0006' for l in c['locations']):
                    c.update(status='unresolved',locations=[],reason='조회 완료 기준 변경은 보류되어 해결되지 않음')
            return REVIEW_SCHEMAS['recheck'].model_validate(raw)
        return super().structured_review(p)


def test_final07_partial_candidate_adopted_only_after_simulated_independent_review(recorded):
    model=PartialAcceptanceReplay(recorded,True)
    budget,events=RecoveryBudget(),[]
    result=ingest_initial(SimpleNamespace(model=model,template=recorded.t,fields=recorded.t.fields),ProjectState(),recorded.text,
                          'equipment.txt',budget=budget,trace=lambda e,d:events.append((e,d)))
    doc=recorded.t.export(result.state)
    assert [len(f['done_criteria']) for f in doc['release_scope']['features']]==[12,4,9,7,3], (result.reviews,model.calls,events[-5:])
    assert any(e=='structured_semantic_regression_partial' for e,d in events)
    assert result.review_blocked and not result.source_review_verified
    assert Source(recorded.text).digest not in result.state.documents
    assert len(result.reviews)<32


# The historical recording ends at the first candidate. The subsequent patch
# and review receipts are explicit simulations, not replayed API responses.
FOLLOWUP = {
    '예약 내역 조회': [
        '직원은 자신의 예약 내역만 조회할 수 있고, 장비 관리자는 전체 예약 내역을 조회할 수 있다.',
        '예약 내역 화면에 반려 사유를 표시한다.',
    ],
    '예약 승인': ['예약 승인은 장비 관리자만 할 수 있다.'],
    '예약 반려': ['예약 반려는 장비 관리자만 할 수 있다.'],
}


class FollowupReplay(PartialAcceptanceReplay):
    def __init__(self, x, outcome):
        super().__init__(x, True)
        self.outcome = outcome
        self.followup_requests = []
        self.final_phases = []
        self.followup_rechecks = []

    def structured_correct(self, p):
        if not self.unrecorded:
            return super().structured_correct(p)
        self.followup_requests.append(deepcopy(p))
        if len(self.followup_requests) != 1:
            raise ModelError('simulation ends after one follow-up', kind='request_rejected')
        assert {t['local_key'] for t in p['repair_targets']} == set(FOLLOWUP)
        assert all(t['path'] == C and t['action'] == 'upsert' for t in p['repair_targets'])
        updates = []
        for t in p['repair_targets']:
            values = FOLLOWUP[t['local_key']].copy()
            if self.outcome == 'wrong_permission' and t['local_key'] == '예약 내역 조회':
                values[0] = '직원은 다른 직원의 예약 내역도 조회할 수 있다.'
            updates.append({'path':C,'local_key':t['local_key'],'mode':'append','value':values,
                'quotes':[self.x.segments[i] for i in t['source_indices']]})
        return StructuredPatch.model_validate({'upsert':updates})

    def structured_review(self,p):
        if not self.followup_requests:
            return super().structured_review(p)
        phase = p['review_phase']
        if phase == 'recheck':
            self.followup_rechecks.append(deepcopy(p))
            targets = {t['local_key']:t for t in self.followup_requests[0]['repair_targets']}
            bad = self.outcome == 'wrong_permission'
            return REVIEW_SCHEMAS[phase].model_validate({'valid':True,'issues':[],
                'issue_checks':[{'issue_id':i['issue_id'],'status':'resolved','locations':[],
                    'reason':'모의 후속 검토: 원문과 실제 추가 조건을 대조함'} for i in p['previous_issues']],
                'change_checks':[{'path':c['path'],'local_key':c['local_key'],
                    'status':'unsupported' if bad and c['local_key']=='예약 내역 조회' else 'supported',
                    'source_indices':targets[c['local_key']]['source_indices'],
                    'reason':'모의 후속 검토: 원문과 권한 조건을 대조함'} for c in p['previous_changes']]})
        self.final_phases.append(phase)
        # This test intentionally stops at the final independent review gate.
        # A successful local change review is not evidence of full source coverage.
        raise ModelError('no recorded final independent response',kind='request_rejected')


@pytest.mark.parametrize('outcome',['correct','wrong_permission'])
def test_final07_remaining_issues_followup_requires_independent_final_review(recorded,outcome):
    model=FollowupReplay(recorded,outcome)
    result=ingest_initial(SimpleNamespace(model=model,template=recorded.t,fields=recorded.t.fields),
        ProjectState(),recorded.text,'equipment.txt',budget=RecoveryBudget())
    assert model.followup_requests and model.followup_rechecks
    request=model.followup_requests[0]
    assert len(request['correction_feedback'])==4
    changes=model.followup_rechecks[0]['previous_changes']
    assert {c['local_key'] for c in changes}==set(FOLLOWUP)
    for c in changes:
        assert c['after']['value'][:len(c['before']['value'])]==c['before']['value']
        assert len(c['after']['value'])>len(c['before']['value'])
    assert result.review_blocked and not result.source_review_verified
    assert Source(recorded.text).digest not in result.state.documents
    doc=recorded.t.export(result.state)
    if outcome=='correct':
        assert [len(f['done_criteria']) for f in doc['release_scope']['features']]==[12,4,9,7,3]
        assert model.final_phases==['coverage'], (result.reviews,model.final_phases)
    else:
        assert not model.final_phases
        assert [len(f['done_criteria']) for f in doc['release_scope']['features']]==[12,4,10,8,3]
        assert '직원은 다른 직원의 예약 내역도 조회할 수 있다.' not in str(doc)
        by_name={f['name']:f['done_criteria'] for f in doc['release_scope']['features']}
        assert by_name['예약 승인'][-1]==FOLLOWUP['예약 승인'][0]
        assert by_name['예약 반려'][-1]==FOLLOWUP['예약 반려'][0]
        assert len(model.followup_requests)==2
        assert {t['local_key'] for t in model.followup_requests[1]['repair_targets']}=={'예약 내역 조회'}
