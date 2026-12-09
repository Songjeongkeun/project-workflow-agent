"""Provider diagnostics and bounded proposal fallback."""
import json
import unittest
from core.claude_runtime import classify_api_error
from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.planning_schema import AdvisoryDraft
from extraction.semantic_reviewer import semantic_review_contract
from tests.test_claude_runtime import StatusError, runtime_for
from tests.test_stage2_slot_extraction import claude_message

class ProviderRegression(unittest.TestCase):
    def test_diagnostic_safe_and_distinct(self):
        for status, category in [(400,'invalid_request'),(401,'authentication'),(403,'permission'),(404,'not_found')]:
            with self.subTest(status=status):
                events=[]
                def handler(**kwargs):
                    raise StatusError(status,'invalid_request_error','SECRET customer data',{'request-id':'req_test123'})
                with self.assertRaises(ModelError):
                    runtime_for(handler).request({},'system','task',AdvisoryDraft,trace=lambda e,d:events.append((e,d)))
                d=dict(events)['claude_api_error']
                self.assertEqual((d['http_status'],d['category'],d['request_id']),(status,category,'req_test123'))
                self.assertFalse(d['retryable']);self.assertNotIn('SECRET',json.dumps(events))
    def test_actual_proposal_contract_fallback(self):
        calls=[];budget=RecoveryBudget(1)
        draft=AdvisoryDraft(completion=[],technology=[],project_type=None,flow=None,exceptions=[])
        def handler(**kwargs):
            calls.append(kwargs)
            if len(calls)==1:raise StatusError(400,'invalid_request_error','Unsupported JSON schema')
            return claude_message(draft.model_dump_json())
        runtime=runtime_for(handler)
        result=run_model_stage(lambda p:runtime.request(p,'system','task',AdvisoryDraft),{},AdvisoryDraft,'advisory_proposal',budget=budget)
        self.assertEqual(result,draft);self.assertEqual(len(calls),2);self.assertEqual(budget.remaining,0)
        self.assertIn('output_config',calls[0]);self.assertNotIn('output_config',calls[1])
    def test_fallback_failure_bounded_auth_no_retry(self):
        for status,expected in [(400,2),(401,1),(403,1)]:
            with self.subTest(status=status):
                calls=[];budget=RecoveryBudget(5)
                def handler(**kwargs):
                    calls.append(kwargs);raise StatusError(status,'invalid_request_error','Unsupported JSON schema')
                runtime=runtime_for(handler)
                with self.assertRaises(ModelError):
                    run_model_stage(lambda p:runtime.request(p,'system','task',AdvisoryDraft),{},AdvisoryDraft,'advisory_proposal',budget=budget)
                self.assertEqual(len(calls),expected);self.assertEqual(budget.remaining,6-expected)
    def test_unknown_bad_request_stops(self):
        self.assertEqual(classify_api_error(StatusError(400,message='unknown failure'),native=True).kind,'request_rejected')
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
        calls=[]
        def handler(**kwargs):
            calls.append(kwargs)
            if len(calls)==1:raise StatusError(400,'invalid_request_error','Unsupported JSON schema')
            return claude_message(draft.model_dump_json())
        runtime=runtime_for(handler);processor.suggest=lambda p:runtime.request(p,'system','task',AdvisoryDraft)
        result=TurnResult(state=result.state);create_proposal(processor,result,RecoveryBudget(),force=True)
        self.assertFalse(result.reviews,result.reviews);self.assertEqual(len(calls),2)
        self.assertEqual(len(pending_batch(result.state).draft.completion),13)
        self.assertEqual(template.export(result.state),doc);self.assertIsNone(handoff_status(template,result.state)['requirements'])
        approved=apply_decision(processor,result.state,'/approve P0001');self.assertFalse(approved.reviews,approved.reviews)
        record_source_review(template,result.state,approved)
        self.assertEqual(handoff_status(template,approved.state)['status'],'ready')
