"""의미 교정의 선택적 메타데이터 null 정규화 검사. 실제 API는 호출하지 않는다."""
import unittest
from types import SimpleNamespace
from core.model_runtime import RecoveryBudget
from core.planning_schema import Template, ProjectState, validate_state
from core.planning_logic import Source, review_segments
from extraction.structured_initial import (StructuredDraft, StructuredPatch, StructuredPatchTarget,
    apply_patch, normalize_semantic_nulls, semantic_permissions, filter_semantic_patch,
    inspect_semantic_patch, inspect_candidate, ingest_initial)
from tests.test_refactor_runtime_and_review import TEMPLATE, field, issue, verdict

DATA = 'data_rules.fields.'
REQ = DATA+'required'
SRC = DATA+'source'
NAME = DATA+'name'
TEXT = '예약 서비스다. 거절할 때는 거절 사유를 필수로 입력한다. 장비 유형을 관리한다.'
KEY = '거절 사유'
QUOTE = '거절할 때는 거절 사유를 필수로 입력한다.'

class NullTests(unittest.TestCase):
    def setUp(self):
        self.template = Template(TEMPLATE)
        self.draft = StructuredDraft(fields=[field('overview.summary','예약 서비스','예약 서비스다.'),
            field(NAME,KEY,QUOTE,KEY),field(REQ,True,QUOTE,KEY),field(SRC,'예약 데이터',QUOTE,KEY)])
        self.null = field(REQ,None,QUOTE,KEY)
        self.review = verdict(issue(REQ,key=KEY,kind='distorted',index=1))

    def normalize(self, patch=None, review=None, draft=None):
        patch = patch if patch is not None else StructuredPatch(upsert=[self.null])
        review = review if review is not None else self.review
        draft = draft if draft is not None else self.draft
        allowed,_ = semantic_permissions(review,self.template,3,draft=draft)
        filtered,_ = filter_semantic_patch(patch,allowed)
        return normalize_semantic_nulls(draft,filtered,allowed,review,self.template,3)

    def test_conditional_required_clear(self):
        patch,allowed,cleared = self.normalize()
        self.assertEqual(cleared,{(REQ,KEY)})
        self.assertFalse(inspect_semantic_patch(self.draft,patch,allowed))
        updated=apply_patch(self.draft,patch)
        self.assertEqual(updated.fields,[f for f in self.draft.fields if f.path!=REQ])
        candidate,report=inspect_candidate(self.template,ProjectState(),updated,Source(TEXT),0,len(TEXT))
        self.assertFalse(report.issues)
        self.assertIsNone(self.template.export(candidate.state)['data_rules']['fields'][0]['required'])
        validate_state(self.template,candidate.state)

    def test_source_clear(self):
        patch,_,cleared=self.normalize(StructuredPatch(upsert=[field(SRC,None,QUOTE,KEY)]),
            verdict(issue(SRC,key=KEY,kind='unsupported',index=1)))
        self.assertEqual(cleared,{(SRC,KEY)})
        self.assertEqual(patch.remove,[StructuredPatchTarget(path=SRC,local_key=KEY)])

    def test_unauthorized_and_explicit_remove_still_filtered(self):
        for raw in (StructuredPatch(upsert=[field(SRC,None,QUOTE,KEY)]),
                    StructuredPatch(remove=[StructuredPatchTarget(path=REQ,local_key=KEY)])):
            patch,allowed,cleared=self.normalize(raw)
            self.assertFalse(cleared);self.assertFalse(patch.remove);self.assertFalse(patch.upsert)
            self.assertNotIn((REQ,KEY,'remove'),allowed)

    def test_missing_relation_classification_regression_not_clearable(self):
        for kind in ('missing','relation','classification','regression'):
            with self.subTest(kind=kind):
                patch,allowed,cleared=self.normalize(review=verdict(issue(REQ,key=KEY,kind=kind,index=1)))
                self.assertFalse(cleared)
                self.assertTrue(inspect_semantic_patch(self.draft,patch,allowed))

    def test_conflicting_issue_protects_value(self):
        review=verdict(*self.review.issues,issue(REQ,key=KEY,kind='missing',index=1))
        self.assertFalse(self.normalize(review=review)[2])

    def test_invalid_evidence_index(self):
        self.assertFalse(self.normalize(review=verdict(issue(REQ,key=KEY,kind='distorted',index=99)))[2])

    def test_new_row_and_nonexisting_field_not_clearable(self):
        draft=StructuredDraft(fields=[f for f in self.draft.fields if f.path!=REQ])
        self.assertFalse(self.normalize(draft=draft)[2])
        review=verdict(issue('data_rules.fields',key='신규',kind='missing',index=1))
        self.assertFalse(self.normalize(StructuredPatch(upsert=[field(REQ,None,QUOTE,'신규')]),review)[2])

    def test_identity_behavior_and_system_fields_protected(self):
        for path,key in ((NAME,KEY),('overview.summary',None),('release_scope.features.id','기능'),
                         (DATA+'related_features',KEY),('release_scope.features.included_in_release','기능')):
            with self.subTest(path=path):
                self.assertFalse(self.normalize(StructuredPatch(upsert=[field(path,None,QUOTE,key)]),
                    verdict(issue(path,key=key,kind='distorted',index=1)))[2])

    def test_false_empty_and_append_not_converted(self):
        for item in (field(REQ,False,QUOTE,KEY),field(REQ,'',QUOTE,KEY),field(REQ,[],QUOTE,KEY),
                     self.null.model_copy(update={'mode':'append'}),self.null.model_copy(update={'feature_keys':['기능']})):
            with self.subTest(item=item):
                self.assertFalse(self.normalize(StructuredPatch(upsert=[item]))[2])

    def test_duplicate_conflict_not_converted(self):
        self.assertFalse(self.normalize(StructuredPatch(upsert=[self.null,field(REQ,False,QUOTE,KEY)]))[2])

    def test_common_apply_patch_stays_strict_and_input_unchanged(self):
        raw=StructuredPatch(upsert=[self.null]); before=raw.model_copy(deep=True); old=self.draft.model_copy(deep=True)
        with self.assertRaisesRegex(ValueError,'explicit_removal_required'):
            apply_patch(self.draft,raw)
        self.normalize(raw)
        self.assertEqual(raw,before);self.assertEqual(self.draft,old)

    def run_flow(self, regression=False):
        raw=StructuredPatch(upsert=[self.null,field('data_rules.input_validation','거절 시 사유 필수',QUOTE)])
        reviews=[];events=[]
        initial=verdict(*self.review.issues,issue('data_rules.input_validation',index=1))
        def review(payload):
            reviews.append(payload)
            if len(reviews)==1:return initial
            return verdict(issue(REQ,key=KEY,kind='regression',index=1)) if regression else verdict()
        model=SimpleNamespace(structured_extract=lambda _:self.draft,structured_correct=lambda _:raw,structured_review=review)
        result=ingest_initial(SimpleNamespace(model=model,template=self.template,fields=self.template.fields),
            ProjectState(),TEXT,'test.txt',budget=RecoveryBudget(1),trace=lambda a,b:events.append((a,b)))
        return result,reviews,events

    def test_real_flow_mocked_reviewer(self):
        result,reviews,events=self.run_flow()
        self.assertTrue(result.source_review_verified)
        self.assertIsNone(self.template.export(result.state)['data_rules']['fields'][0]['required'])
        self.assertEqual(len(reviews),2)
        self.assertTrue(any(a=='structured_semantic_null_normalized' for a,b in events))
        changes=next(b['changes'] for a,b in events if a=='structured_initial_semantic_patch')
        self.assertIsNone(next(c['after'] for c in changes if c['path']==REQ))
        self.assertEqual(self.template.export(result.state)['data_rules']['input_validation'],'거절 시 사유 필수')

    def test_regression_rolls_back(self):
        result,_,_=self.run_flow(regression=True)
        self.assertTrue(result.review_blocked)
        self.assertTrue(self.template.export(result.state)['data_rules']['fields'][0]['required'])
        self.assertNotIn('data_rules.input_validation',result.state.cells)
