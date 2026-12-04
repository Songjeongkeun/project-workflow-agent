"""의미 교정의 범위 외 변경만 제외하는 회귀 검사(외부 API 없음)."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from core.model_runtime import RecoveryBudget
from core.planning_schema import Template, ProjectState, validate_state
from extraction.structured_initial import (StructuredDraft, StructuredField, StructuredPatch,
    StructuredPatchTarget, SemanticIssue, SemanticTarget, StructuredVerdict,
    filter_semantic_patch, inspect_semantic_patch, apply_patch, ingest_initial)

POLICY = 'policies.behavior_and_state_changes'
SUMMARY = 'overview.summary'
SOURCE = '도서 신청 서비스를 제공한다. 승인 대기 상태를 저장한다. 거절 상태를 저장한다.'

def field(path, value, key=None):
    return StructuredField(path=path, local_key=key, value=value, quotes=[value])

class ScopeFilterTests(unittest.TestCase):
    def setUp(self):
        self.old = field(POLICY, '승인 대기 상태를 저장한다.')
        self.add = field(POLICY, '거절 상태를 저장한다.')
        self.summary = field(SUMMARY, '도서 신청 서비스를 제공한다.')
        self.draft = StructuredDraft(fields=[self.old,self.summary])
        self.allowed = {(POLICY,None,'upsert')}
        self.extra = field(SUMMARY,'허위 정보')
        self.missing = SemanticIssue(kind='missing', description='거절 상태 누락',source_indices=[2],
                        targets=[SemanticTarget(path=POLICY,action='upsert')])
        self.template = Template(Path(__file__).resolve().parents[1]/'templates'/'planning-template.json')

    def test_mixed_upsert_filters_only_extra(self):
        raw = StructuredPatch(upsert=[self.add,self.extra])
        filtered, ignored = filter_semantic_patch(raw,self.allowed)
        self.assertEqual(filtered.upsert,[self.add])
        self.assertEqual(ignored,[(SUMMARY,None,'upsert')])
        self.assertEqual(inspect_semantic_patch(self.draft,filtered,self.allowed),[])
        self.assertEqual(raw.upsert,[self.add,self.extra])
        filtered.upsert[0].quotes.clear()
        self.assertTrue(raw.upsert[0].quotes)

    def test_wrong_action_remove_ignored(self):
        raw=StructuredPatch(remove=[StructuredPatchTarget(path=POLICY)],upsert=[self.add])
        filtered,ignored=filter_semantic_patch(raw,self.allowed)
        self.assertFalse(filtered.remove)
        self.assertEqual(filtered.upsert,[self.add])
        self.assertEqual(ignored,[(POLICY,None,'remove')])

    def test_allowed_remove_preserved_when_upsert_forbidden(self):
        raw=StructuredPatch(remove=[StructuredPatchTarget(path=POLICY)],upsert=[self.add])
        filtered,_=filter_semantic_patch(raw,{(POLICY,None,'remove')})
        self.assertFalse(filtered.upsert)
        self.assertEqual(apply_patch(self.draft,filtered).fields,[self.summary])

    def test_row_scope_is_exact(self):
        path='policies.exceptions.condition'
        a,b=field(path,'조건 A','a'),field(path,'조건 B','b')
        filtered,ignored=filter_semantic_patch(StructuredPatch(upsert=[a,b]),{(path,'a','upsert')})
        self.assertEqual(filtered.upsert,[a])
        self.assertEqual(ignored,[(path,'b','upsert')])

    def test_all_forbidden_no_effect(self):
        filtered,_=filter_semantic_patch(StructuredPatch(upsert=[self.extra]),self.allowed)
        self.assertEqual(inspect_semantic_patch(self.draft,filtered,self.allowed),['semantic_repair_no_effect'])

    def test_allowed_conflicting_updates_still_fail(self):
        filtered,_=filter_semantic_patch(StructuredPatch(upsert=[self.add,self.old,self.extra]),self.allowed)
        self.assertIn('conflicting_patch_updates',inspect_semantic_patch(self.draft,filtered,self.allowed)[0])

    def run_flow(self, raw, final_review=None):
        calls,events=[],[]
        reviews=iter([StructuredVerdict(valid=False,issues=[self.missing]),final_review or StructuredVerdict(valid=True,issues=[])])
        def review(payload):
            calls.append(('review',payload)); return next(reviews)
        def correct(payload):
            calls.append(('correct',payload)); return raw
        model=SimpleNamespace(structured_extract=lambda _:self.draft,structured_review=review,structured_correct=correct)
        processor=SimpleNamespace(model=model,template=self.template,fields=self.template.fields)
        budget=RecoveryBudget(4)
        result=ingest_initial(processor,ProjectState(),SOURCE,'test.txt',budget=budget,trace=lambda e,d:events.append((e,d)))
        validate_state(self.template,result.state)
        return result,calls,events,budget

    def test_flow_keeps_allowed_no_retry_and_reviews_only_applied(self):
        raw=StructuredPatch(upsert=[self.add,self.extra],remove=[StructuredPatchTarget(path=SUMMARY)])
        result,calls,events,budget=self.run_flow(raw)
        self.assertTrue(result.source_review_verified)
        self.assertEqual(result.state.cells[SUMMARY].value,self.summary.value)
        self.assertEqual(result.state.cells[POLICY].value,self.old.value+'\n'+self.add.value)
        self.assertEqual([c[0] for c in calls],['review','correct','review'])
        self.assertEqual(budget.remaining,3)
        self.assertEqual([c['path'] for c in calls[-1][1]['previous_changes']],[POLICY])
        ignored=[d for e,d in events if e=='structured_semantic_scope_filtered']
        self.assertEqual(len(ignored),1)
        self.assertEqual(len(ignored[0]['ignored_targets']),2)

    def test_invalid_allowed_quote_still_blocks(self):
        bad=self.add.model_copy(update={'quotes':['원문에 없는 문장']})
        result,calls,events,budget=self.run_flow(StructuredPatch(upsert=[bad,self.extra]))
        self.assertTrue(result.review_blocked)
        self.assertEqual(result.state.cells[POLICY].value,self.old.value)
        self.assertEqual([c[0] for c in calls],['review','correct','correct'])

    def test_regression_still_rolls_back(self):
        regression=self.missing.model_copy(update={'kind':'regression'})
        result,_,_,_=self.run_flow(StructuredPatch(upsert=[self.add,self.extra]),StructuredVerdict(valid=False,issues=[regression]))
        self.assertTrue(result.review_blocked)
        self.assertEqual(result.state.cells[POLICY].value,self.old.value)

    def test_all_forbidden_still_blocks_without_changes(self):
        result,calls,_,_=self.run_flow(StructuredPatch(upsert=[self.extra]))
        self.assertTrue(result.review_blocked)
        self.assertEqual(result.state.cells[SUMMARY].value,self.summary.value)
        self.assertEqual([c[0] for c in calls],['review','correct','correct'])

if __name__=='__main__': unittest.main()
