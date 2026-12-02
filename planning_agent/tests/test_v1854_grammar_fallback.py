"""Regression of the recorded HTTP 400 grammar-size failure; no live API."""
import json
import unittest
from core.claude_runtime import classify_api_error, response_contract, compact_schema
from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.planning_schema import AdvisoryDraft
from tests.test_claude_runtime import StatusError, runtime_for
from tests.test_stage2_slot_extraction import claude_message

# Unmasked portion of the actual provider message (18.53 diagnostics).
MESSAGE = ('The compiled grammar is too large, [redacted] would cause [redacted]. '
           'Simplify your tool schemas or reduce the number of strict tools.')


class GrammarFallbackTests(unittest.TestCase):
    def draft(self):
        return AdvisoryDraft(completion=[], technology=[], project_type=None, flow=None, exceptions=[])

    def execute(self, handler, budget, events):
        runtime = runtime_for(handler)
        return run_model_stage(lambda p: runtime.request(p, 'system', 'task', AdvisoryDraft,
                               trace=lambda e,d: events.append((e,d))), {}, AdvisoryDraft,
                               'advisory_proposal', budget=budget)

    def test_actual_message_uses_non_strict_wire_and_original_contract(self):
        calls, events = [], []
        budget = RecoveryBudget(5)
        draft = self.draft()
        def handler(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise StatusError(400, 'invalid_request_error', MESSAGE)
            return claude_message(draft.model_dump_json())
        self.assertEqual(self.execute(handler, budget, events), draft)
        self.assertEqual(len(calls), 2)
        self.assertEqual(budget.remaining, 4)
        self.assertIn('output_config', calls[0])
        self.assertNotIn('output_config', calls[1])
        self.assertNotIn('tools', calls[1])
        self.assertNotIn('tool_choice', calls[1])
        schema = calls[1]['system'].split('<response_schema>\n',1)[1].split('\n</response_schema>',1)[0]
        self.assertEqual(json.loads(schema), compact_schema(response_contract(AdvisoryDraft)[0]))
        diagnostic = dict(events)['claude_api_error']
        self.assertEqual(diagnostic['schema_error_marker'], 'compiled grammar is too large')
        self.assertEqual(diagnostic['kind'], 'provider_schema_complexity')
        self.assertTrue(diagnostic['retryable'])
        self.assertEqual(dict(events)['claude_request']['output_mode'], 'schema_guided_json')

    def test_fallback_same_error_stops(self):
        calls = []; budget = RecoveryBudget(5)
        def handler(**kwargs):
            calls.append(kwargs)
            raise StatusError(400, 'invalid_request_error', MESSAGE)
        with self.assertRaises(ModelError) as exc:
            self.execute(handler, budget, [])
        self.assertEqual(exc.exception.kind, 'request_rejected')
        self.assertEqual(len(calls), 2)
        self.assertEqual(budget.remaining, 4)

    def test_no_budget_stops(self):
        calls = []; budget = RecoveryBudget(0)
        def handler(**kwargs):
            calls.append(kwargs)
            raise StatusError(400, 'invalid_request_error', MESSAGE)
        with self.assertRaises(ModelError) as exc:
            self.execute(handler, budget, [])
        self.assertEqual(exc.exception.kind, 'provider_schema_complexity')
        self.assertEqual(len(calls), 1)
        self.assertEqual(budget.remaining, 0)

    def test_fallback_invalid_json_or_contract_rejected(self):
        for invalid in ('not JSON', '{"completion": [], "technology": [], "project_type": null, "flow": null, "exceptions": [], "unknown": 1}', '{"completion": "wrong"}', '{"completion": [], "completion": []}'):
            with self.subTest(invalid=invalid):
                calls = []; budget = RecoveryBudget(5)
                def handler(**kwargs):
                    calls.append(kwargs)
                    if len(calls) == 1:
                        raise StatusError(400, 'invalid_request_error', MESSAGE)
                    return claude_message(invalid)
                with self.assertRaises(ModelError) as exc:
                    self.execute(handler, budget, [])
                self.assertEqual(exc.exception.kind, 'response_schema')
                # v18.59: one retry for the distinct schema failure after
                # the grammar fallback; repeated malformed output still stops.
                self.assertEqual(len(calls), 3)
                self.assertEqual(budget.remaining, 3)
                self.assertIn('output_config', calls[0])
                self.assertTrue(all('output_config' not in c for c in calls[1:]))

    def test_other_status_or_non_native_does_not_trigger_grammar_fallback(self):
        for status, native in ((401, True), (403, True), (400, False), (404, True), (413, True)):
            with self.subTest(status=status, native=native):
                self.assertEqual(classify_api_error(StatusError(status, 'invalid_request_error', MESSAGE), native=native).kind, 'request_rejected')

    def test_normal_native_unchanged(self):
        calls = []; budget = RecoveryBudget(5); draft = self.draft()
        def handler(**kwargs):
            calls.append(kwargs)
            return claude_message(draft.model_dump_json())
        self.assertEqual(self.execute(handler, budget, []), draft)
        self.assertEqual(len(calls), 1)
        self.assertIn('output_config', calls[0])
        self.assertEqual(budget.remaining, 5)

    def test_thirteen_features_actual_error_through_proposal_and_handoff(self):
        from types import SimpleNamespace
        from core.planning_schema import Template, Row, Cell, ensure_public_ids, validate_state, REVIEW_VERSION, CompletionReview
        from core.planning_logic import TurnResult
        from proposals.proposal_flow import create_proposal, handoff_status, digest, pending_batch, apply_decision, record_source_review
        from tests.test_required8_regression import TEMPLATE, F, ready_state, draft_for
        template = Template(TEMPLATE); state = ready_state(template)
        for i in range(3,15):
            rid=f'R{i:04d}'; name=f'기록 처리 {i}'
            state.rows[rid]=Row(path='release_scope.features',label=name)
            for field,value in [('name',name),('behavior_and_value',f'담당자가 기록 {i}을 처리한다.'),('included_in_release',True)]:
                state.cells[F+field+'@'+rid]=Cell(value=value,evidence=[])
        ensure_public_ids(state); validate_state(template,state)
        doc=template.export(state); state.source_review_digest=digest(doc); state.source_review_version=REVIEW_VERSION
        draft=draft_for(state,doc); self.assertEqual(len(draft.completion),13)
        calls=[]
        def handler(**kwargs):
            calls.append(kwargs)
            if len(calls)==1: raise StatusError(400,'invalid_request_error',MESSAGE)
            return claude_message(draft.model_dump_json())
        runtime=runtime_for(handler)
        processor=SimpleNamespace(template=template,suggest=lambda p:runtime.request(p,'system','task',AdvisoryDraft),review_completion=lambda p:CompletionReview(conflicts=[]))
        result=TurnResult(state=state.model_copy(deep=True)); create_proposal(processor,result,RecoveryBudget(),force=True)
        self.assertFalse(result.reviews,result.reviews); self.assertEqual(len(calls),2)
        self.assertEqual(len(pending_batch(result.state).draft.completion),13)
        self.assertEqual(template.export(result.state),doc); self.assertIsNone(handoff_status(template,result.state)['requirements'])
        approved=apply_decision(processor,result.state,'/approve P0001'); self.assertFalse(approved.reviews,approved.reviews)
        record_source_review(template,result.state,approved)
        self.assertEqual(handoff_status(template,approved.state)['status'],'ready')
