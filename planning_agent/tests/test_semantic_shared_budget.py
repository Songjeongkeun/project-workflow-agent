"""공유 복구 예산 및 의미 교정 종료 조건의 회귀 검사. 외부 API 호출 없음."""
import unittest
from types import SimpleNamespace
from core.model_runtime import RecoveryBudget, ModelError, MAX_EXTRA_ATTEMPTS
from core.planning_schema import ProjectState, Template, validate_state
from extraction.structured_initial import StructuredDraft, StructuredPatch, ingest_initial
from tests.test_refactor_runtime_and_review import TEMPLATE, field, issue, verdict


class SharedBudgetTests(unittest.TestCase):
    def run_case(self, count, *, remaining=4, structural=False, retry=False, stop=None):
        template = Template(TEMPLATE)
        source = '도서 검색 서비스다. 회원만 이용한다. 기록은 30일 보관한다. 검색어를 검증한다. 중복 요청을 차단한다. PC 브라우저에서 사용한다.'
        paths = ['policies.eligibility_and_permissions', 'data_rules.storage_and_management',
                 'data_rules.input_validation', 'data_rules.error_and_integrity_handling', 'release_scope.access_install_and_run']
        quotes = ['회원만 이용한다.', '기록은 30일 보관한다.', '검색어를 검증한다.', '중복 요청을 차단한다.', 'PC 브라우저에서 사용한다.']
        items = [issue(p, q, index=i+1) for i,(p,q) in enumerate(zip(paths,quotes))]
        fixes = [StructuredPatch(upsert=[field(p,q,q)]) for p,q in zip(paths,quotes)]
        good = field('overview.summary','도서 검색 서비스다.','도서 검색 서비스다.')
        initial = StructuredDraft(fields=[good if not structural else field('overview.summary','도서 검색 서비스다.','없는 인용')])
        budget = RecoveryBudget(remaining)
        calls, events = [], []
        reviews = 0
        attempted = 0
        def review(payload):
            nonlocal reviews
            calls.append(('review',payload))
            i = reviews
            reviews += 1
            if stop == 'no_progress' and i >= 1:
                return verdict(*items[:count])
            if stop == 'regression' and i >= 1:
                return verdict(issue('overview.summary','기존 정보 손실',kind='regression'))
            if stop == 'no_target':
                return verdict(items[0].model_copy(update={'targets':[]}))
            return verdict(*items[i:count])
        def correct(payload):
            nonlocal attempted
            calls.append(('correct',payload))
            if payload['repair_kind']=='structure':
                return StructuredPatch(upsert=[good])
            if stop == 'api':
                raise ModelError('API 거부',kind='request_rejected')
            if retry and attempted == 0:
                attempted += 1
                return {}
            attempted += 1
            return fixes[payload['revision']-1]
        model = SimpleNamespace(structured_extract=lambda _:initial, structured_review=review, structured_correct=correct)
        base = ProjectState()
        result = ingest_initial(SimpleNamespace(model=model,template=template,fields=template.fields),base,source,'test.txt',budget=budget,trace=lambda a,b:events.append((a,b)))
        validate_state(template,result.state)
        self.assertEqual(base,ProjectState())
        self.assertGreaterEqual(budget.remaining,0)
        return result,budget,[p for a,p in calls if a=='correct'],events

    def test_four_semantic_revisions_without_structural_repair(self):
        result,budget,calls,_=self.run_case(4)
        self.assertTrue(result.source_review_verified)
        self.assertEqual(budget.remaining,0)
        self.assertEqual([p['revision'] for p in calls],[1,2,3,4])

    def test_test06_pattern_one_structure_three_semantic(self):
        result,budget,calls,_=self.run_case(3,structural=True)
        self.assertTrue(result.source_review_verified)
        self.assertEqual(budget.remaining,0)
        self.assertEqual([p['repair_kind'] for p in calls],['structure','semantic','semantic','semantic'])

    def test_retry_consumes_shared_budget(self):
        result,budget,calls,_=self.run_case(4,retry=True)
        self.assertTrue(result.review_blocked)
        self.assertEqual(budget.remaining,0)
        self.assertEqual([p['revision'] for p in calls],[1,1,2,3])
        self.assertTrue(calls[1]['recovery_feedback'])

    def test_zero_budget_clean_and_unresolved(self):
        for count in (0,1):
            with self.subTest(count=count):
                result,budget,calls,_=self.run_case(count,remaining=0)
                self.assertEqual(result.source_review_verified,count==0)
                self.assertEqual(calls,[])
                self.assertEqual(budget.remaining,0)
                self.assertEqual(any('의미 복구 예산을 소진했어.' in m for m in result.reviews),count==1)

    def test_early_success_keeps_budget(self):
        result,budget,calls,_=self.run_case(1)
        self.assertTrue(result.source_review_verified)
        self.assertEqual(budget.remaining,3)
        self.assertEqual(len(calls),1)

    def test_no_progress_and_regression_stop(self):
        for stop in ('no_progress','regression'):
            with self.subTest(stop=stop):
                result,budget,calls,_=self.run_case(4,stop=stop)
                self.assertTrue(result.review_blocked)
                self.assertEqual(budget.remaining,3)
                self.assertEqual(len(calls),1)
                self.assertNotIn('policies.eligibility_and_permissions',result.state.cells)

    def test_no_targets_stop_without_spending(self):
        result,budget,calls,_=self.run_case(1,stop='no_target')
        self.assertTrue(result.review_blocked)
        self.assertEqual(budget.remaining,4)
        self.assertEqual(calls,[])
        self.assertIn('의미 복구 대상이 지정되지 않았어.',result.reviews)
        self.assertNotIn('의미 복구 예산을 소진했어.',result.reviews)

    def test_terminal_api_error_keeps_draft(self):
        result,budget,calls,_=self.run_case(4,stop='api')
        self.assertTrue(result.review_blocked)
        self.assertEqual(budget.remaining,3)
        self.assertEqual(len(calls),1)
        self.assertEqual(result.state.cells['overview.summary'].value,'도서 검색 서비스다.')

    def test_five_semantic_revisions(self):
        result,budget,calls,_=self.run_case(5,remaining=5)
        self.assertTrue(result.source_review_verified)
        self.assertEqual(budget.remaining,0)
        self.assertEqual([p['revision'] for p in calls],[1,2,3,4,5])

    def test_one_structure_four_semantic_share_five(self):
        result,budget,calls,_=self.run_case(4,remaining=5,structural=True)
        self.assertTrue(result.source_review_verified)
        self.assertEqual(budget.remaining,0)
        self.assertEqual([p['repair_kind'] for p in calls],['structure']+['semantic']*4)

    def test_default_shared_budget_five(self):
        self.assertEqual(MAX_EXTRA_ATTEMPTS,5)
        self.assertEqual(RecoveryBudget().remaining,5)
