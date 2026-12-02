"""읽기 전용 행 참조, 재시도 구간 복원과 기존 쓰기 권한의 분리 검증."""
import unittest
from types import SimpleNamespace
from core.model_runtime import RecoveryBudget
from core.planning_schema import Template, ProjectState
from core.planning_logic import Source, coverage_issues
from extraction.structured_initial import StructuredDraft, inspect_candidate, semantic_permissions, ingest_initial
from extraction.semantic_references import actual_location, candidate_aliases, candidate_rows, unchanged_read_row, row_read_targets
from extraction.semantic_reviewer import coverage_errors, coverage_ledger, accuracy_errors, recover_coverage_entries, relevant_ledger
from extraction.structured_contracts import MissingCheck, AccuracyVerdict, issue_id
from extraction.semantic_correction import restrict_permissions
from tests.test_stage3_semantic_review import (TEMPLATE, TEXT, SEG, F, D, S, SUMMARY, STORAGE, POLICY,
    field, fact, loc, issue, verdict, coverage_from_request, review_draft)

class RowReferenceTests(unittest.TestCase):
    def setUp(self):
        self.t=Template(TEMPLATE)
        self.d=StructuredDraft(fields=[field(SUMMARY,'자료 신청 서비스'),field(STORAGE,SEG[2],2),
            field(F+'name','자료 신청',3,'apply'),field(F+'priority','P0',3,'apply'),
            field(D+'name','기록',2,'record'),field(D+'required',False,2,'record')])
        self.c,r=inspect_candidate(self.t,ProjectState(),self.d,Source(TEXT),0,len(TEXT))
        self.assertFalse(r.issues);self.d=r.normalized; self.s=self.c.state
        self.a=candidate_aliases(self.d,self.s)
        self.rid=next(k for k,v in self.s.rows.items() if v.path==F[:-1])
    def check(self,v):return coverage_errors(v,TEXT,self.t,self.d,self.s,coverage_only=True)
    def coverage(self,*issues):return coverage_from_request({'source_segments':[{'index':i,'text':s} for i,s in enumerate(SEG)],'current_draft':review_draft(self.d,SEG)},issues)
    def row_coverage(self,target):
        v=self.coverage();v.coverage[3].facts[0].targets=[target];return v
    def test_internal_row_ref(self):self.assertFalse(self.check(self.row_coverage(loc(F[:-1],self.rid))))
    def test_local_key_row_ref(self):self.assertFalse(self.check(self.row_coverage(loc(F[:-1],'apply'))))
    def test_public_id_row_ref(self):self.assertFalse(self.check(self.row_coverage(loc(F[:-1],'FEAT-001'))))
    def test_unknown_id(self):self.assertTrue(self.check(self.row_coverage(loc(F[:-1],'R9999'))))
    def test_wrong_collection(self):self.assertTrue(self.check(self.row_coverage(loc(D[:-1],self.rid))))
    def test_precise_retry_feedback(self):
        errors=self.check(self.row_coverage(loc(F[:-1],'R9999')))
        self.assertIn('coverage_invalid_read_location:source_ref=3:fact=1:'+F[:-1]+'@R9999',errors)
    def test_no_item(self):self.assertTrue(self.check(self.row_coverage(loc(F[:-1]))))
    def test_no_evidence(self):
        for key,cell in self.s.cells.items():
            if key.endswith('@'+self.rid):cell.evidence=[]
        self.assertFalse(actual_location(loc(F[:-1],self.rid),self.t,self.s,self.a))
        self.assertTrue(self.check(self.row_coverage(loc(F[:-1],self.rid))))
    def test_system_owned(self):self.assertTrue(self.check(self.row_coverage(loc(F+'id',self.rid))))
    def test_false_value_allowed(self):self.assertTrue(actual_location(loc(D+'required','record'),self.t,self.s,self.a))
    def test_original_ledger_unchanged(self):
        v=self.row_coverage(loc(F[:-1],self.rid));old=v.model_dump();self.assertFalse(self.check(v));self.assertEqual(old,v.model_dump());self.assertEqual(coverage_ledger(v)[3]['targets'],[{'path':F[:-1],'item':self.rid}])
    def test_common_validator_unchanged(self):self.assertTrue(any('coverage_invalid_scalar_target' in e for e in coverage_issues(self.row_coverage(loc(F[:-1],self.rid)),TEXT,self.t,self.s,self.a,required=True)))
    def test_inventory_readable_paths(self):
        row=next(r for r in candidate_rows(self.d,self.s,self.t) if r['internal_id']==self.rid)
        self.assertIn(F+'name',row['readable_fields']);self.assertIn(F+'priority',row['readable_fields']);self.assertNotIn(F+'id',row['readable_fields']);self.assertNotIn(F+'done_criteria',row['readable_fields'])
    def test_accuracy_accepts_row_reference(self):
        c=self.coverage(issue(POLICY));a=AccuracyVerdict(valid=True,issues=[],missing_checks=[MissingCheck(issue_id=issue_id(c.issues[0]),status='represented',locations=[loc(F[:-1],self.rid)],reason='모의 근거')]);self.assertFalse(accuracy_errors(a,c,TEXT,self.t,self.d,self.s))
        a.missing_checks[0].locations=[loc(D[:-1],self.rid)];self.assertTrue(accuracy_errors(a,c,TEXT,self.t,self.d,self.s))
    def test_read_does_not_expand_write(self):
        v=self.row_coverage(loc(F[:-1],self.rid));self.assertFalse(self.check(v));allowed,_=semantic_permissions(v,self.t,len(SEG),draft=self.d,existing_state=self.s);self.assertFalse(restrict_permissions(v,self.t,len(SEG),self.d,self.s,allowed))
    def test_retry_restores_missing_valid_entry(self):
        old=self.coverage();new=old.model_copy(deep=True);new.coverage.pop(0);self.assertTrue(self.check(new));merged=recover_coverage_entries(old,new,TEXT,self.t,self.d,self.s,coverage_only=True);self.assertFalse(self.check(merged));self.assertEqual(old,merged)
    def test_retry_preserves_new_valid_judgment(self):
        old=self.coverage();new=old.model_copy(deep=True);new.coverage[0].facts[0].description='새 검토 내용';self.assertEqual(new,recover_coverage_entries(old,new,TEXT,self.t,self.d,self.s))
    def test_retry_does_not_restore_invalid_old_entry(self):
        old=self.row_coverage(loc(F[:-1],'R9999'));new=old.model_copy(deep=True);new.coverage.pop(3);self.assertTrue(self.check(recover_coverage_entries(old,new,TEXT,self.t,self.d,self.s)))
    def test_retry_keeps_new_missing_issue(self):
        old=self.coverage();new=self.coverage(issue(POLICY,index=0));self.assertEqual(new,recover_coverage_entries(old,new,TEXT,self.t,self.d,self.s))
    def test_retry_not_hide_new_description(self):
        old=self.coverage();new=old.model_copy(deep=True);new.coverage[3].facts[0].description='새 독립 사실';new.coverage[3].facts[0].targets=[loc(F[:-1],'R9999')];self.assertTrue(self.check(recover_coverage_entries(old,new,TEXT,self.t,self.d,self.s)))
    def test_retry_duplicate_not_silently_repaired(self):
        old=self.coverage();new=old.model_copy(deep=True);new.coverage.append(new.coverage[0]);self.assertTrue(self.check(recover_coverage_entries(old,new,TEXT,self.t,self.d,self.s)))
    def test_related_ledger_row_ref_matches_local_key(self):
        ledger=coverage_ledger(self.row_coverage(loc(F[:-1],self.rid)));out=relevant_ledger(ledger,[{'path':F+'priority','local_key':'apply'}],[],template=self.t,draft=self.d,state=self.s);self.assertIn(ledger[3],out)
    def test_changed_row_not_previous_false_positive_evidence(self):
        target=loc(F[:-1],self.rid);self.assertTrue(unchanged_read_row(target,self.t,self.s,self.a,self.s,self.a));after=self.s.model_copy(deep=True);after.cells[F+'priority@'+self.rid].value='P1';self.assertFalse(unchanged_read_row(target,self.t,after,self.a,self.s,self.a))

    def test_real_flow_retries_only_coverage_and_preserves_valid_entry(self):
        calls=[]; events=[];budget=RecoveryBudget()
        def review(req):
            calls.append(req)
            v=coverage_from_request(req)
            if len(calls)==1:
                v.coverage[3].facts[0].targets=[loc(F[:-1],'R9999')]
            else:
                self.assertIn('recovery_feedback',req)
                v.coverage[3].facts[0].targets=[loc(F[:-1],self.rid)]
                v.coverage.pop(0)
            return v
        def correct(req):self.fail('읽기 참조 오류는 교정 권한을 만들면 안 됨')
        model=SimpleNamespace(supports_scoped_semantic_review=True,structured_extract=lambda _:self.d,structured_review=review,structured_correct=correct)
        result=ingest_initial(SimpleNamespace(model=model,template=self.t,fields=self.t.fields),ProjectState(),TEXT,'fixture.txt',budget=budget,trace=lambda e,d:events.append((e,d)))
        self.assertTrue(result.source_review_verified);self.assertEqual(len(calls),2);self.assertEqual(budget.remaining,4)
        self.assertTrue(any(e=='structured_semantic_coverage_retry_preserved' and d['source_refs']==[0] for e,d in events))
        self.assertEqual(self.t.export(result.state),self.t.export(self.s))

if __name__=='__main__':unittest.main()
