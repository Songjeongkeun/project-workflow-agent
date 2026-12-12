# 회귀 동작을 검증한다.
import json
import unittest
from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.planning_schema import AdvisoryDraft
from extraction.semantic_reviewer import semantic_review_contract

class ProviderRegression(unittest.TestCase):
    def test_relation_review_contract(self):
        for phase,scoped in [('accuracy',True),('combined',True),('combined',False)]:
            prompt,_=semantic_review_contract(phase,scoped)
            self.assertIn('표시·조회·검색·필터',prompt);self.assertIn('일부 기능만 연결된 배열',prompt);self.assertIn('기존 정상 연결은 유지',prompt)
        self.assertNotIn('기능별 역방향 관계 점검',semantic_review_contract('coverage',True)[0])


    def test_thirteen_features_proposal_failure_preserves_and_success_requires_approval(self):
        from types import SimpleNamespace
        from core.planning_schema import Template, Row, Cell, ensure_public_ids, validate_state, REVIEW_VERSION, CompletionReview
        from core.planning_logic import TurnResult
        from proposals.proposal_flow import create_proposal, handoff_status, digest, pending_batch, apply_decision, record_source_review
        from tests.test_required8_regression import TEMPLATE, F, ready_state, draft_for
        template=Template(TEMPLATE);state=ready_state(template)
        for i in range(3,15):
            rid=f'R{i:04d}';name=f'기록 처리 {i}'
            state.rows[rid]=Row(path='release_scope.features',label=name)
            for field,value in [('name',name),('behavior_and_value',f'담당자가 기록 {i}을 처리한다.'),('included_in_release',True)]:
                state.cells[F+field+'@'+rid]=Cell(value=value,evidence=[])
        ensure_public_ids(state);validate_state(template,state)
        doc=template.export(state);state.source_review_digest=digest(doc);state.source_review_version=REVIEW_VERSION
        def fail(payload):raise ModelError('rejected',kind='request_rejected')
        processor=SimpleNamespace(template=template,suggest=fail,review_completion=lambda p:CompletionReview(conflicts=[]))
        result=TurnResult(state=state.model_copy(deep=True));create_proposal(processor,result,RecoveryBudget(),force=True)
        self.assertEqual(template.export(result.state),doc);self.assertEqual(result.state.proposal_generation_status,'failed')
        self.assertIsNone(handoff_status(template,result.state)['requirements'])
        draft=draft_for(state,doc);self.assertEqual(len(draft.completion),13)
        from providers.gpt.runtime import GPTRuntime, GPTSettings
        from tests.test_gpt_runtime import Client, response
        client=Client(response(draft.model_dump_json()))
        runtime=GPTRuntime(GPTSettings(schema_mode='guided'),client=client)
        processor.suggest=lambda p:runtime.request(p,'system','task',AdvisoryDraft)
        result=TurnResult(state=result.state);create_proposal(processor,result,RecoveryBudget(),force=True)
        self.assertFalse(result.reviews,result.reviews);self.assertEqual(len(client.calls),1)
        self.assertEqual(len(pending_batch(result.state).draft.completion),13)
        self.assertEqual(template.export(result.state),doc);self.assertIsNone(handoff_status(template,result.state)['requirements'])
        approved=apply_decision(processor,result.state,'/approve P0001');self.assertFalse(approved.reviews,approved.reviews)
        record_source_review(template,result.state,approved)
        self.assertEqual(handoff_status(template,approved.state)['status'],'ready')
