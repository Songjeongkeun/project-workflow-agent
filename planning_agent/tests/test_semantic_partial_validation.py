"""의미 교정의 일부 구조 오류를 보류하는 회귀 검사. 실제 API는 호출하지 않는다."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from core.model_runtime import RecoveryBudget, ModelError
from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState, Template, validate_state
from extraction.structured_initial import (
    StructuredDraft, StructuredField, StructuredPatch, StructuredPatchTarget,
    StructuredVerdict, SemanticIssue, SemanticTarget, apply_patch, ingest_initial,
    inspect_candidate, semantic_permissions, salvage_semantic_patch, DraftProblem,
)

SUMMARY = 'overview.summary'
POLICY = 'policies.eligibility_and_permissions'
STORAGE = 'data_rules.storage_and_management'
DATA = 'data_rules.fields'
FEATURE = 'release_scope.features'
EXCEPTION = 'policies.exceptions'
TEXT = ('도서 검색 서비스를 제공한다. 회원만 검색할 수 있다. 기록은 30일 보관한다. '
        '도서 검색 기능을 제공한다. 검색 이력을 저장한다. 오류가 발생하면 안내한다.')


def field(path, value, quote, key=None, refs=()):
    return StructuredField(path=path, local_key=key, value=value, quotes=[quote], feature_keys=list(refs))


def issue(path, key=None, kind='missing', action='upsert', index=1):
    return SemanticIssue(kind=kind, description=path+' '+str(key), source_indices=[index],
                         targets=[SemanticTarget(path=path, local_key=key, action=action)])


def verdict(*issues):
    return StructuredVerdict(valid=not issues, issues=list(issues))


class PartialValidationTests(unittest.TestCase):
    def setUp(self):
        self.template = Template(Path(__file__).resolve().parents[1]/'templates'/'planning-template.json')
        self.source = Source(TEXT)
        self.base = ProjectState()
        self.summary = field(SUMMARY, '도서 검색', '도서 검색 서비스를 제공한다.')
        self.draft = StructuredDraft(fields=[self.summary])
        self.good = field(POLICY, '회원만 검색 가능', '회원만 검색할 수 있다.')
        self.bad = field(STORAGE, '30일 보관', '원문에 없는 인용')
        self.review = verdict(issue(POLICY), issue(STORAGE,index=2))

    def salvage(self, patch, review=None, draft=None, report_override=None):
        draft = draft or self.draft
        review = review or self.review
        candidate, old_report = inspect_candidate(self.template,self.base,draft,self.source,0,len(TEXT))
        self.assertFalse(old_report.issues)
        allowed,_ = semantic_permissions(review,self.template,len(review_segments(TEXT)),draft=draft,existing_state=candidate.state)
        _,report = inspect_candidate(self.template,self.base,apply_patch(draft,patch),self.source,0,len(TEXT))
        self.assertTrue(report.issues)
        if report_override is not None:
            report.problems = report_override
        return salvage_semantic_patch(self.template,self.base,draft,patch,allowed,review,self.source,0,len(TEXT),report)

    def test_mixed_quote_preserves_good_and_original(self):
        raw = StructuredPatch(upsert=[self.good,self.bad]); before=raw.model_copy(deep=True)
        patch,candidate,report,deferred = self.salvage(raw)
        self.assertEqual(patch.upsert,[self.good]); self.assertFalse(report.issues)
        self.assertEqual(deferred,{(STORAGE,None)})
        self.assertEqual(candidate.state.cells[SUMMARY].value,self.summary.value)
        self.assertEqual(candidate.state.cells[POLICY].value,self.good.value)
        self.assertNotIn(STORAGE,candidate.state.cells)
        self.assertEqual(raw,before); self.assertEqual(self.draft.fields,[self.summary]); self.assertEqual(self.base,ProjectState())
        validate_state(self.template,candidate.state)

    def test_unknown_feature_ref_does_not_block_other_field(self):
        feature = field(FEATURE+'.name','도서 검색','도서 검색 기능을 제공한다.','검색')
        name = field(DATA+'.name','검색 이력','검색 이력을 저장한다.','이력')
        bad = field(DATA+'.related_features',None,'검색 이력을 저장한다.','이력',refs=('검색','없는 기능'))
        draft = StructuredDraft(fields=[self.summary,feature,name])
        patch,candidate,report,deferred = self.salvage(StructuredPatch(upsert=[bad,self.good]),
            verdict(issue(DATA+'.related_features','이력',kind='relation'),issue(POLICY)),draft)
        self.assertEqual(patch.upsert,[self.good]);self.assertEqual(deferred,{(bad.path,'이력')})
        self.assertEqual(self.template.export(candidate.state)['data_rules']['fields'][0]['related_features'],[])

    def test_new_row_atomic_when_detail_bad(self):
        name = field(DATA+'.name','검색 이력','검색 이력을 저장한다.','이력')
        bad = field(DATA+'.purpose','이력 저장','잘못된 근거','이력')
        patch,candidate,_,deferred = self.salvage(StructuredPatch(upsert=[name,bad,self.good]),
            verdict(issue(DATA,'이력'),issue(POLICY)))
        self.assertEqual(patch.upsert,[self.good]); self.assertEqual(deferred,{(name.path,'이력'),(bad.path,'이력')})
        self.assertEqual(self.template.export(candidate.state)['data_rules']['fields'],[])

    def test_dependent_new_feature_reference_also_deferred(self):
        bad = field(FEATURE+'.name','도서 검색','없는 근거','검색')
        name = field(DATA+'.name','검색 이력','검색 이력을 저장한다.','이력')
        ref = field(DATA+'.related_features',None,'검색 이력을 저장한다.','이력',refs=('검색',))
        patch,candidate,_,deferred = self.salvage(StructuredPatch(upsert=[bad,name,ref,self.good]),
            verdict(issue(FEATURE,'검색'),issue(DATA,'이력'),issue(POLICY)))
        self.assertEqual(patch.upsert,[self.good]); self.assertEqual(len(deferred),3)
        self.assertFalse(candidate.state.rows)

    def test_independent_existing_row_fields_can_be_separated(self):
        name = field(DATA+'.name','검색 이력','검색 이력을 저장한다.','이력')
        old = field(DATA+'.purpose','검색 이력 저장','검색 이력을 저장한다.','이력')
        bad = field(DATA+'.source','원문 없음','잘못된 근거','이력')
        update = field(DATA+'.purpose','검색 기록 관리','검색 이력을 저장한다.','이력')
        draft=StructuredDraft(fields=[self.summary,name,old])
        patch,candidate,_,deferred=self.salvage(StructuredPatch(upsert=[bad,update,self.good]),
            verdict(issue(DATA+'.source','이력'),issue(DATA+'.purpose','이력'),issue(POLICY)),draft)
        self.assertEqual(patch.upsert,[update,self.good]);self.assertEqual(deferred,{(bad.path,'이력')})
        self.assertEqual(self.template.export(candidate.state)['data_rules']['fields'][0]['purpose'],update.value)

    def test_invalid_type_with_good_field(self):
        bad=field(STORAGE,True,'기록은 30일 보관한다.')
        patch,_,_,deferred=self.salvage(StructuredPatch(upsert=[bad,self.good]))
        self.assertEqual(patch.upsert,[self.good]);self.assertEqual(deferred,{(STORAGE,None)})

    def test_invalid_only_still_rejected(self):
        self.assertIsNone(self.salvage(StructuredPatch(upsert=[self.bad])))

    def test_global_error_still_rejected(self):
        self.assertIsNone(self.salvage(StructuredPatch(upsert=[self.bad,self.good]),
            report_override=[DraftProblem('state_validation:unattributed',())]))

    def test_unmodified_target_error_still_rejected(self):
        self.assertIsNone(self.salvage(StructuredPatch(upsert=[self.bad,self.good]),
            report_override=[DraftProblem('unknown',((SUMMARY,None),))]))

    def test_removal_and_reclassification_not_split(self):
        old=field(STORAGE,'30일 보관','기록은 30일 보관한다.')
        draft=StructuredDraft(fields=[self.summary,old])
        bad=field('data_rules.input_validation','30일 보관','잘못된 근거')
        remove=StructuredPatchTarget(path=STORAGE)
        move=issue(STORAGE,kind='classification',action='remove')
        move.targets.append(SemanticTarget(path=bad.path,action='upsert'))
        patch,candidate,_,deferred=self.salvage(StructuredPatch(remove=[remove],upsert=[bad,self.good]),
            verdict(move,issue(POLICY)),draft)
        self.assertFalse(patch.remove); self.assertEqual(patch.upsert,[self.good])
        self.assertEqual(deferred,{(STORAGE,None),(bad.path,None)})
        self.assertEqual(candidate.state.cells[STORAGE].value,old.value)

    def test_independent_valid_removal_survives(self):
        old=field('user_problem.current_method','기존 방식','도서 검색 서비스를 제공한다.')
        draft=StructuredDraft(fields=[self.summary,old])
        remove=StructuredPatchTarget(path=old.path)
        patch,candidate,_,deferred=self.salvage(StructuredPatch(remove=[remove],upsert=[self.bad,self.good]),
            verdict(issue(old.path,kind='unsupported',action='remove'),*self.review.issues),draft)
        self.assertEqual(patch.remove,[remove]); self.assertEqual(patch.upsert,[self.good])
        self.assertNotIn(old.path,candidate.state.cells); self.assertEqual(deferred,{(STORAGE,None)})

    def flow(self, reviews, patches, budget=4):
        calls=[];events=[];reviews=iter(reviews);patches=iter(patches)
        def review(payload):
            calls.append(('review',payload));v=next(reviews)
            if isinstance(v,Exception):raise v
            return v
        def correct(payload):calls.append(('correct',payload));return next(patches)
        processor=SimpleNamespace(model=SimpleNamespace(structured_extract=lambda _:self.draft,
            structured_review=review,structured_correct=correct),template=self.template,fields=self.template.fields)
        counter=RecoveryBudget(budget)
        result=ingest_initial(processor,self.base,TEXT,'test.txt',budget=counter,trace=lambda e,d:events.append((e,d)))
        validate_state(self.template,result.state)
        return result,calls,events,counter

    def test_flow_rechecks_only_applied_changes_and_retains_unresolved_issue(self):
        remaining=verdict(self.review.issues[1]); mixed=StructuredPatch(upsert=[self.bad,self.good])
        result,calls,events,budget=self.flow([self.review,remaining],[mixed],budget=1)
        self.assertTrue(result.review_blocked);self.assertFalse(result.source_review_verified)
        self.assertEqual(result.state.cells[POLICY].value,self.good.value);self.assertNotIn(STORAGE,result.state.cells)
        self.assertEqual([name for name,_ in calls],['review','correct','review'])
        self.assertEqual([c['path'] for c in calls[-1][1]['previous_changes']],[POLICY])
        self.assertEqual(len(calls[-1][1]['previous_issues']),2)
        self.assertEqual(budget.remaining,0)
        self.assertTrue(any(e=='structured_semantic_validation_filtered' for e,_ in events))

    def test_flow_second_revision_can_repair_deferred_field(self):
        remaining=verdict(self.review.issues[1]); fixed=self.bad.model_copy(update={'quotes':['기록은 30일 보관한다.']})
        result,calls,_,budget=self.flow([self.review,remaining,verdict()],
             [StructuredPatch(upsert=[self.bad,self.good]),StructuredPatch(upsert=[fixed])])
        self.assertTrue(result.source_review_verified);self.assertEqual(result.state.cells[STORAGE].value,self.bad.value)
        self.assertEqual(budget.remaining,2)
        self.assertEqual([n for n,_ in calls],['review','correct','review','correct','review'])

    def test_flow_regression_still_rolls_back(self):
        regression=verdict(issue(POLICY,kind='regression'))
        result,_,_,_=self.flow([self.review,regression],[StructuredPatch(upsert=[self.bad,self.good])])
        self.assertTrue(result.review_blocked);self.assertNotIn(POLICY,result.state.cells)

    def test_flow_no_progress_still_rolls_back(self):
        result,_,_,_=self.flow([self.review,self.review],[StructuredPatch(upsert=[self.bad,self.good])])
        self.assertTrue(result.review_blocked);self.assertNotIn(POLICY,result.state.cells)

    def test_flow_review_failure_still_rolls_back(self):
        error=ModelError('API 중단',kind='request_rejected')
        result,_,_,_=self.flow([self.review,error],[StructuredPatch(upsert=[self.bad,self.good])])
        self.assertTrue(result.review_blocked);self.assertNotIn(POLICY,result.state.cells)

    def test_flow_normal_patch_uses_original_route(self):
        fixed=self.bad.model_copy(update={'quotes':['기록은 30일 보관한다.']})
        result,calls,events,budget=self.flow([self.review,verdict()],[StructuredPatch(upsert=[fixed,self.good])])
        self.assertTrue(result.source_review_verified); self.assertEqual(budget.remaining,3)
        self.assertEqual([n for n,_ in calls],['review','correct','review'])
        self.assertFalse(any(e=='structured_semantic_validation_filtered' for e,_ in events))


if __name__=='__main__':unittest.main()
