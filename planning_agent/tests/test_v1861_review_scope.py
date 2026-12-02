"""Review simplification and retention exception regression (no live API)."""
from types import SimpleNamespace
from unittest.mock import Mock
import json
import pytest
from core.planning_schema import AdvisoryDraft, SuggestedCompletion, SuggestedPatch, SuggestedDeliveryDetail, Target, Cell, CompletionReview
from core.technology_policy import required_technology_areas
from proposals.proposal_flow import review_payload, review_key, review_selected_proposal, selected_review_payload


@pytest.mark.parametrize('policy,required', [
    ('예약 이력은 이용 완료일 또는 취소일로부터 90일 후 삭제하되 진행 중인 예약은 삭제하지 않는다.', True),
    ('주문 기록은 14일 후 삭제하지만 법적 보존 대상은 삭제하지 않는다.', True),
    ('로그는 7일 동안 보관한다. 개인정보는 보관하지 않는다.', True),
    ('Retain logs for 30 days but never delete active records.', True),
    ('30일 후 삭제하지 않는다.', False),
    ('개인정보는 보관하지 않는다.', False),
    ('입력은 30분 동안 유지하되 메모리에만 보관한다.', False),
    ('Retain inputs for 30 minutes but in-memory only.', False),
    ('입력을 처리한 직후 삭제한다.', False),
    ('30일 후 검토한다.', False),
])
def test_storage_requirement_with_retention_and_exceptions(policy,required):
    document = {'release_scope': {'project_type':'정적 웹사이트'},
                'data_rules': {'storage_and_management':policy}}
    assert ('database' in required_technology_areas(document)) is required


def inputs():
    document = {'release_scope': {'features':[{'id':'FEAT-001','behavior_and_value':'자료를 조회한다.'}]},
                'policies': {'behavior_and_state_changes':'권한 있는 사용자만 조회한다.'}}
    draft = AdvisoryDraft(completion=[SuggestedCompletion(feature_id='FEAT-001',criteria=['권한 있는 사용자는 조회할 수 있다.'])],
        technology=[],project_type=None,flow=None,exceptions=[])
    state = SimpleNamespace(cells={'overview.summary':Cell(value='자료 조회',evidence=[])})
    return document,draft,state


@pytest.mark.parametrize('kind', ['plain','patch','delivery'])
def test_review_payload_retains_evidence_only_when_needed(kind):
    doc,draft,state=inputs()
    if kind=='patch':
        draft.patches=[SuggestedPatch(target=Target(path='overview.summary'),previous_value='자료 조회',value='자료 조회 기능',reason='명확화',related_features=[])]
    if kind=='delivery':
        draft.delivery_details=[SuggestedDeliveryDetail(feature_id='FEAT-001',choice='웹',reason='전달')]
    payload=review_payload(doc,draft,state)
    assert payload['requirements']==doc
    assert payload['draft']==draft.model_dump(mode='json')
    assert 'completion' not in payload  # only the duplicate is removed
    assert ('existing_cells' in payload)==(kind!='plain')
    if kind!='plain':
        assert payload['existing_cells']=={'overview.summary':'자료 조회'}
    assert payload['reviewed_patch_ids_expected']==(['S1'] if kind=='patch' else [])
    assert state.cells['overview.summary'].value=='자료 조회'


def test_exact_batch_receipt_reuse_is_visible_and_does_not_call_model():
    doc,draft,state=inputs()
    batch=SimpleNamespace(approval_review_digest=None,approval_review=None, draft=draft,
        completion_repairs=[],decision_history=[],selected=[],rejected_items=[],invalidated_items=[],
        review_digest=review_key(doc,draft),delivery_updates=[],reviewed_patch_ids=[],
        proposal_policy_version=None,recommendation_request=None)
    reviewer=Mock(side_effect=AssertionError('unexpected model call'))
    events=[]
    receipt, candidate, repairs=review_selected_proposal(SimpleNamespace(review_completion=reviewer),state,batch,draft,
        [('C1','C',draft.completion[0])],doc,lambda _:[],trace=lambda name,data:events.append((name,data)))
    assert receipt==CompletionReview(conflicts=[])
    assert candidate==draft and repairs==[]
    reviewer.assert_not_called()
    assert events==[('proposal_approval_review_reused',{'items':['C1'],'source':'whole_batch'})]
