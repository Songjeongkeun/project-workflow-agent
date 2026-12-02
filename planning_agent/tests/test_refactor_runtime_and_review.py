"""공통 모델 호출과 실제 의미 교정 흐름의 회귀 검사. 외부 API 호출 없음."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.planning_schema import ProjectState, Template, validate_state
from core.planning_logic import TurnResult
from proposals.proposal_flow import record_source_review, handoff_status
from extraction.structured_initial import (StructuredDraft, StructuredField, StructuredPatch, StructuredPatchTarget,
    StructuredVerdict, SemanticIssue, SemanticTarget, ingest_initial, semantic_permissions, inspect_semantic_patch)

TEMPLATE = Path(__file__).resolve().parents[1] / 'templates' / 'planning-template.json'


def field(path, value, quote, key=None):
    return StructuredField(path=path, value=value, quotes=[quote], local_key=key)


def issue(path, description='원문 정보 누락', key=None, kind='missing', index=0, action='upsert'):
    return SemanticIssue(kind=kind, description=description, source_indices=[index],
                         targets=[SemanticTarget(path=path, local_key=key, action=action)])


def verdict(*issues):
    return StructuredVerdict(valid=not issues, issues=list(issues))


class RuntimeTests(unittest.TestCase):
    def test_normal_call_without_retry(self):
        budget = RecoveryBudget(2)
        self.assertEqual(run_model_stage(lambda _: verdict(), {}, StructuredVerdict, 'test', budget=budget), verdict())
        self.assertEqual(budget.remaining, 2)

    def test_schema_error_retries_with_feedback(self):
        calls = []
        def model(payload):
            calls.append(payload)
            return {} if len(calls) == 1 else verdict()
        budget = RecoveryBudget(1)
        run_model_stage(model, {'original': []}, StructuredVerdict, 'test', budget=budget)
        self.assertEqual(budget.remaining, 0)
        self.assertEqual(calls[1]['recovery_feedback']['kind'], 'response_schema')

    def test_feedback_contains_rejected_candidate(self):
        calls = []
        def model(payload):
            calls.append(payload)
            return verdict(issue('overview.summary')) if len(calls) == 1 else verdict()
        run_model_stage(model, {}, StructuredVerdict, 'test', check=lambda v: ['missing'] if v.issues else [])
        self.assertFalse(calls[1]['recovery_feedback']['previous_response']['valid'])

    def test_no_budget_preserves_rejected_only_when_requested(self):
        rejected = verdict(issue('overview.summary'))
        result = run_model_stage(lambda _: rejected, {}, StructuredVerdict, 'test', budget=RecoveryBudget(0),
                                 check=lambda _: ['invalid'], preserve_rejected=True)
        self.assertEqual(result, rejected)
        with self.assertRaises(ModelError):
            run_model_stage(lambda _: rejected, {}, StructuredVerdict, 'test', budget=RecoveryBudget(0), check=lambda _: ['invalid'])

    def test_other_stage_error_not_retried(self):
        error = ModelError('other', kind='candidate_validation'); error.failed_stage = 'other'
        calls = []
        def model(payload):
            calls.append(payload); raise error
        with self.assertRaises(ModelError):
            run_model_stage(model, {}, StructuredVerdict, 'test')
        self.assertEqual(len(calls), 1)

    def test_terminal_error_not_retried(self):
        budget = RecoveryBudget(4)
        def model(_): raise ModelError('bad key', kind='request_rejected')
        with self.assertRaises(ModelError):
            run_model_stage(model, {}, StructuredVerdict, 'test', budget=budget)
        self.assertEqual(budget.remaining, 4)

    def test_rate_limit_backoff(self):
        calls = []
        def model(payload):
            calls.append(payload)
            if len(calls) == 1:
                error = ModelError('rate limit', kind='rate_limited_transient'); error.retry_after = 3
                raise error
            return verdict()
        with patch('core.model_runtime.sleep') as sleep:
            run_model_stage(model, {}, StructuredVerdict, 'test')
        sleep.assert_called_once_with(3)

    def test_original_payload_is_not_mutated(self):
        payload = {'items': []}
        def model(data):
            data['items'].append('changed'); return verdict()
        run_model_stage(model, payload, StructuredVerdict, 'test')
        self.assertEqual(payload, {'items': []})


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.template = Template(TEMPLATE)
        self.source = '도서 검색을 제공한다. 기록은 30일 보관한다. 회원만 검색할 수 있다.'
        self.base = ProjectState()
        self.draft = StructuredDraft(fields=[field('overview.summary', '도서 검색', '도서 검색을 제공한다.'),
            field('data_rules.storage_and_management', '30일 보관', '기록은 30일 보관한다.')])
        self.missing = issue('policies.eligibility_and_permissions', '회원 제한 누락', index=2)
        self.fixed = StructuredPatch(upsert=[field('policies.eligibility_and_permissions', '회원만 검색 가능', '회원만 검색할 수 있다.')])

    def run_case(self, reviews, patches=(), budget=4, draft=None):
        reviews, patches = iter(reviews), iter(patches)
        self.calls = []; self.events = []
        def review(payload):
            self.calls.append(('review', payload)); value = next(reviews)
            if isinstance(value, Exception): raise value
            return value
        def correct(payload):
            self.calls.append(('correct', payload)); return next(patches)
        model = SimpleNamespace(structured_extract=lambda _: draft or self.draft,
                                structured_review=review, structured_correct=correct)
        self.processor = SimpleNamespace(model=model, template=self.template, fields=self.template.fields)
        result = ingest_initial(self.processor, self.base, self.source, 'test.txt', budget=RecoveryBudget(budget),
                                trace=lambda stage, data: self.events.append((stage, data)))
        validate_state(self.template, result.state)
        self.assertEqual(self.base, ProjectState())
        return result

    def test_clean_draft_only_one_review(self):
        result = self.run_case([verdict()])
        self.assertTrue(result.source_review_verified)
        self.assertEqual([a for a, _ in self.calls], ['review'])

    def test_missing_fact_repaired_then_verified(self):
        result = self.run_case([verdict(self.missing), verdict()], [self.fixed])
        self.assertTrue(result.source_review_verified)
        self.assertEqual(result.state.cells['policies.eligibility_and_permissions'].value, '회원만 검색 가능')
        self.assertEqual(result.state.cells['data_rules.storage_and_management'].value, '30일 보관')
        self.assertTrue(self.calls[-1][1]['previous_changes'])
        self.assertEqual([a for a, _ in self.calls], ['review', 'correct', 'review'])

    def test_no_permission_means_no_mutation(self):
        missing = self.missing.model_copy(update={'targets': []})
        result = self.run_case([verdict(missing)])
        self.assertTrue(result.review_blocked)
        self.assertFalse(result.source_review_verified)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result.state.cells['overview.summary'].value, '도서 검색')
        self.assertEqual(result.state.documents, [])

    def test_invalid_review_target_does_not_block_valid_target(self):
        wrong = issue('not.a.field')
        result = self.run_case([verdict(wrong, self.missing), verdict()], [self.fixed])
        self.assertTrue(result.source_review_verified)
        self.assertEqual(len(self.calls[1][1]['repair_targets']), 1)

    def test_invalid_quote_patch_keeps_original(self):
        wrong = StructuredPatch(upsert=[field('policies.eligibility_and_permissions', '회원만 검색 가능', '없는 인용')])
        result = self.run_case([verdict(self.missing)], [wrong, wrong])
        self.assertTrue(result.review_blocked)
        self.assertNotIn('policies.eligibility_and_permissions', result.state.cells)
        self.assertEqual(result.state.cells['overview.summary'].value, '도서 검색')

    def test_regression_rolls_back_patch(self):
        target = issue('data_rules.storage_and_management', '보관 조건 추가', index=1)
        wrong = StructuredPatch(upsert=[field('data_rules.storage_and_management', '90일 보관', '기록은 30일 보관한다.')])
        result = self.run_case([verdict(target), verdict(issue('data_rules.storage_and_management', '기존 30일 손실', kind='regression', index=1))], [wrong])
        self.assertTrue(result.review_blocked)
        self.assertEqual(result.state.cells['data_rules.storage_and_management'].value, '30일 보관')

    def test_second_review_failure_keeps_prepatch_candidate(self):
        failure = ModelError('API 중단', kind='request_rejected')
        result = self.run_case([verdict(self.missing), failure], [self.fixed])
        self.assertTrue(result.review_blocked)
        self.assertNotIn('policies.eligibility_and_permissions', result.state.cells)

    def test_no_progress_stops_with_valid_draft(self):
        result = self.run_case([verdict(self.missing), verdict(self.missing)], [self.fixed])
        self.assertTrue(result.review_blocked)
        self.assertNotIn('policies.eligibility_and_permissions', result.state.cells)
        self.assertEqual(len(self.calls), 3)

    def test_unresolved_review_can_persist_without_approval(self):
        result = self.run_case([verdict(self.missing)], budget=0)
        record_source_review(self.template, self.base, result)
        self.assertEqual(result.state.source_review_status, 'failed')
        self.assertIn('회원 제한 누락', result.state.source_review_issues)
        restored = ProjectState.model_validate_json(result.state.model_dump_json())
        status = handoff_status(self.template, restored)
        self.assertEqual(status['status'], 'verification_failed')
        self.assertIsNone(status['requirements'])

    def test_missing_new_state_field_is_backward_compatible(self):
        state = ProjectState.model_validate({'version': 1})
        self.assertEqual(state.source_review_issues, [])

    def test_verified_full_review_clears_previous_failures(self):
        before = ProjectState(source_review_status='failed', source_review_issues=['기존 문제'])
        result = TurnResult(state=before.model_copy(deep=True), source_review_verified=True, reviewed_project=True)
        record_source_review(self.template, before, result)
        self.assertEqual(result.state.source_review_status, 'verified')
        self.assertEqual(result.state.source_review_issues, [])

    def test_new_failure_does_not_lose_previous_failure(self):
        before = ProjectState(source_review_status='failed', source_review_issues=['기존 문제'])
        result = TurnResult(state=before.model_copy(deep=True), reviews=['새 문제'], review_blocked=True)
        record_source_review(self.template, before, result)
        self.assertEqual(result.state.source_review_issues, ['기존 문제', '새 문제'])

    def test_empty_permission_denies_nonempty_patch(self):
        self.assertIn('semantic_repair_scope_violation', inspect_semantic_patch(self.draft, self.fixed, set())[0])

    def test_wrong_action_denies_patch(self):
        self.assertIn('semantic_repair_scope_violation', inspect_semantic_patch(self.draft, self.fixed,
            {('policies.eligibility_and_permissions', None, 'remove')})[0])

    def test_scalar_extra_key_normalized(self):
        allowed, warnings = semantic_permissions(verdict(issue('overview.summary', key='irrelevant')), self.template, 3)
        self.assertEqual(allowed, {('overview.summary', None, 'upsert')})
        self.assertEqual(warnings, [])

    def test_bad_source_index_does_not_authorize_patch(self):
        allowed, warnings = semantic_permissions(verdict(issue('overview.summary', index=3)), self.template, 3)
        self.assertFalse(allowed); self.assertTrue(warnings)

    def test_conflicting_target_actions_removed_only_for_that_cell(self):
        allowed, warnings = semantic_permissions(verdict(issue('overview.summary'), issue('overview.summary', action='remove'), self.missing), self.template, 3)
        self.assertEqual(allowed, {('policies.eligibility_and_permissions', None, 'upsert')}); self.assertTrue(warnings)

    def test_system_path_is_not_authorized(self):
        allowed, warnings = semantic_permissions(verdict(issue('release_scope.features.id', key='a')), self.template, 3)
        self.assertFalse(allowed); self.assertTrue(warnings)


if __name__ == '__main__':
    unittest.main()
