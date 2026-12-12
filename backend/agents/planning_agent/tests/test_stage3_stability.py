# 의미 검토의 응답 정규화 및 선택 복구 검증 (실제 API 호출 없음).
import unittest
from types import SimpleNamespace
from core.model_runtime import RecoveryBudget
from core.planning_logic import Source
from core.planning_schema import Template, ProjectState
from extraction.structured_initial import StructuredDraft, inspect_candidate
from extraction.structured_contracts import CoverageReadResponse, AccuracyVerdict, RecheckVerdict, PriorIssueCheck, issue_id
from extraction.semantic_reviewer import (normalize_coverage_entries, pending_coverage_refs,
    merge_coverage_retry, coverage_errors, decode_coverage_read_response, normalize_review_receipts, SemanticReviewer)
from extraction.semantic_references import coverage_read_catalog, candidate_aliases, review_draft
from tests.test_stage3_semantic_review import TEMPLATE, TEXT, SEG, SUMMARY, POLICY, STORAGE, F, field, loc, issue, coverage_from_request

class StabilityTests(unittest.TestCase):
    def setUp(self):
        self.t=Template(TEMPLATE)
        self.d=StructuredDraft(fields=[field(SUMMARY,SEG[0]),field(STORAGE,SEG[2],2),field(F+'name','자료 신청',3,'apply')])
        self.c,r=inspect_candidate(self.t,ProjectState(),self.d,Source(TEXT),0,len(TEXT))
        self.assertFalse(r.issues);self.d=r.normalized;self.s=self.c.state
        self.req={'source_segments':[{'index':i,'text':s} for i,s in enumerate(SEG)],'current_draft':review_draft(self.d,SEG)}
    def coverage(self,*issues):return coverage_from_request(self.req,issues)
    def check(self,v):return coverage_errors(v,TEXT,self.t,self.d,self.s,coverage_only=True)
    def pending(self,v):return pending_coverage_refs(v,TEXT,self.t,self.d,self.s)
    def merge(self,old,new):return merge_coverage_retry(old,new,TEXT,self.t,self.d,self.s)
    def test_empty_duplicate_preserves_all_facts(self):
        v=self.coverage(issue(POLICY)); original=v.model_copy(deep=True)
        v.coverage=[e.model_copy(update={'facts':[]}) for e in v.coverage]+v.coverage
        self.assertEqual(normalize_coverage_entries(v,len(SEG)),original)
        self.assertFalse(self.check(normalize_coverage_entries(v,len(SEG))))
    def test_identical_duplicate(self):
        v=self.coverage();v.coverage.append(v.coverage[0]);self.assertFalse(self.check(normalize_coverage_entries(v,len(SEG))))
    def test_conflicting_duplicate(self):
        v=self.coverage();e=v.coverage[0].model_copy(deep=True);e.facts[0].description='다른 사실';v.coverage.append(e)
        n=normalize_coverage_entries(v,len(SEG));self.assertTrue(self.check(n));self.assertEqual(self.pending(n),[0])
    def test_empty_only(self):
        v=self.coverage();v.coverage[0].facts=[];self.assertEqual(self.pending(normalize_coverage_entries(v,len(SEG))),[0])
    def test_out_of_range(self):
        v=self.coverage();v.coverage.append(v.coverage[0].model_copy(update={'source_ref':999}));n=normalize_coverage_entries(v,len(SEG));self.assertTrue(self.check(n));self.assertEqual(self.pending(n),list(range(len(SEG))))
    def test_partial_retry_preserves_missing_and_reindexes(self):
        old=self.coverage(issue(POLICY));old.coverage[3].facts[0].targets=[loc(F[:-1])]
        self.assertEqual(self.pending(old),[3]);new=self.coverage();new.coverage=[new.coverage[3]]
        m=self.merge(old,new);self.assertFalse(self.check(m));self.assertEqual(m.issues,old.issues);self.assertEqual(m.coverage[1].facts[0].issue_indices,[0])
    def test_unsolicited_conflicting_retry_does_not_erase_missing(self):
        old=self.coverage(issue(POLICY));old.coverage[3].facts[0].targets=[loc(F[:-1])]
        m=self.merge(old,self.coverage());self.assertTrue(self.check(m));self.assertIn(old.issues[0],m.issues)
    def test_catalog_has_no_collection_only_refs(self):
        cat=coverage_read_catalog(self.t,self.s,candidate_aliases(self.d,self.s));self.assertTrue(cat);self.assertFalse(any(x['path'] in self.t.rows and x['item'] is None for x in cat))
        self.assertEqual(len({x['ref'] for x in cat}),len(cat))
    def test_decode_read_and_missing(self):
        cat=coverage_read_catalog(self.t,self.s,candidate_aliases(self.d,self.s));ref=next(x['ref'] for x in cat if x['path']==SUMMARY)
        raw={'coverage':[{'source_ref':0,'facts':[{'description':SEG[0],'disposition':'represented','read_refs':[ref],'reason':'실제 값','missing_targets':[]}]},{'source_ref':1,'facts':[{'description':SEG[1],'disposition':'unresolved','read_refs':[],'reason':'누락','missing_targets':[{'path':POLICY,'local_key':None,'action':'upsert'}]}]}]}
        v=decode_coverage_read_response(CoverageReadResponse.model_validate(raw),cat)
        self.assertEqual(v.coverage[0].facts[0].targets,[loc(SUMMARY)]);self.assertEqual(v.coverage[1].facts[0].issue_indices,[0]);self.assertEqual(v.issues[0].source_indices,[1]);self.assertFalse(v.valid)
        raw['coverage'][0]['facts'][0]['read_refs']=['T9999'];v=decode_coverage_read_response(CoverageReadResponse.model_validate(raw),cat);self.assertTrue(any('invalid_read_reference' in e for e in self.check(v)))
    def test_model_adapter_uses_new_contract_and_scoped_feedback(self):
        from providers.gpt.adapter import GPTExtractor
        model=GPTExtractor(); cat=coverage_read_catalog(self.t,self.s,candidate_aliases(self.d,self.s));calls=[]
        def request(payload,prompt,schema,*,review=False):
            self.assertTrue(review);calls.append(payload);self.assertIs(schema,CoverageReadResponse)
            self.assertIn('read_catalog',payload);self.assertNotIn('previous_response',payload['recovery_feedback'])
            self.assertEqual([e['source_ref'] for e in payload['recovery_feedback']['previous_facts']],[1])
            self.assertNotIn('issue_indices',payload['recovery_feedback']['previous_facts'][0]['facts'][0])
            return schema(coverage=[])
        model.request=request
        req={'review_phase':'coverage','coverage_read_contract':True,'read_catalog':cat,'retry_source_refs':[1],
             'recovery_feedback':{'previous_response':self.coverage(issue(POLICY)).model_dump(mode='json'),'issues':['test']}}
        self.assertEqual(model.structured_review(req).coverage,[]);self.assertEqual(len(calls),1)
        self.assertIn('previous_response',req['recovery_feedback'])
    def test_retry_scope_and_budget_in_real_reviewer(self):
        old=self.coverage(issue(POLICY));old.coverage[3].facts[0].targets=[loc(F[:-1])]
        new=self.coverage();new.coverage=[new.coverage[3]];calls=[];events=[];budget=RecoveryBudget()
        def review(req):
            calls.append(req)
            if len(calls)==1:return old
            self.assertEqual(req['retry_source_refs'],[3]);return new
        r=SemanticReviewer(SimpleNamespace(structured_review=review,supports_scoped_semantic_review=True),self.t,self.t.fields,TEXT,0,{},budget,lambda e,d:events.append((e,d)))
        result=r.call_review('coverage',{},self.check,recover=self.merge,pending_refs=self.pending)
        self.assertEqual(result.issues,old.issues);self.assertEqual(budget.remaining,4);self.assertEqual(len(calls),2)
        self.assertTrue(any(e=='structured_semantic_coverage_retry_scope' for e,d in events))
    def test_identical_recheck_receipts_only(self):
        i=issue(POLICY);a=PriorIssueCheck(issue_id=issue_id(i),status='unresolved',locations=[],reason='미해결')
        b=a.model_copy(update={'status':'resolved'});v=RecheckVerdict(valid=True,issues=[],issue_checks=[a,a,b],change_checks=[])
        self.assertEqual(normalize_review_receipts(v).issue_checks,[a,b]);self.assertEqual(len(v.issue_checks),3)
    def test_receipt_normalization_no_change_to_coverage(self):
        v=self.coverage(issue(POLICY));self.assertEqual(normalize_review_receipts(v),v)

if __name__=='__main__':unittest.main()
