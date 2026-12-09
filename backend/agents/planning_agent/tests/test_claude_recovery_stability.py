"""실패 로그 재현과 독립 판단/교정 권한/토큰/예산 회귀 검사. 실제 API 키를 쓰지 않는다."""
import json
import unittest
from pathlib import Path
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import patch
from core.claude_runtime import OUTPUT_LIMIT, output_budget
from core.model_runtime import MAX_EXTRA_ATTEMPTS, MAX_STAGE_ATTEMPTS, RecoveryBudget, ModelError, run_model_stage
from core.planning_logic import Source, review_segments
from core.planning_schema import Template, ProjectState, CoverageTarget, IDENTITIES
from extraction.initial_strategy import initial_partitions, indexed_model_payload, feature_catalog
from extraction.semantic_correction import actual_changes, build_correction_plan, semantic_permissions, issue_affects_changes
from extraction.semantic_references import normalize_semantic_verdict
from extraction.semantic_reviewer import coverage_errors, accuracy_errors, recheck_errors, merge_recheck
from extraction.semantic_validator import (assessment_errors, apply_assessments, validate_semantic_correction,
                                           new_change_errors, _source_claim_matches)
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import (StructuredDraft, StructuredPatch, StructuredField, StructuredVerdict,
    SemanticIssue, SemanticTarget, CoverageVerdict, AccuracyVerdict, IssueAuditVerdict, IssueAssessment,
    RecheckVerdict, PriorIssueCheck, ChangeCheck, issue_id, issue_records, issue_locations, hold_issue, unique_issues)
from experiment import ExperimentPlanningProcessor
from tests.test_claude_runtime import runtime_for, Result, DEFAULT_REVIEW_MODEL, claude_message

ROOT=Path(__file__).resolve().parents[1]
F='release_scope.features.'; D='data_rules.fields.'; LINK=D+'related_features'
FIXTURE=ROOT/'tests'/'fixtures'/'claude_test01_replay.json'

class HistoricalReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data=json.loads(FIXTURE.read_text(encoding='utf8'))
        cls.text=cls.data['source_text']; cls.segments=review_segments(cls.text)
        cls.template=Template(ROOT/'templates'/'planning-template.json')

    def initial(self):
        draft=StructuredDraft.model_validate(self.data['draft'])
        result, report=inspect_candidate(self.template,ProjectState(),draft,Source(self.text),0,len(self.text))
        self.assertFalse(report.issues)
        return result,report.normalized

    def test_real_failed_review_and_both_patches(self):
        data=self.data; t=self.template; text=self.text; seg=self.segments; source=Source(text)
        self.assertEqual(sha256(text.encode()).hexdigest(),data['source_digest'])
        candidate,draft=self.initial(); self.assertEqual(len(draft.fields),294)
        coverage=CoverageVerdict.model_validate(data['coverage']); self.assertFalse(coverage_errors(coverage,text,t,draft,candidate.state,coverage_only=True))
        accuracy=AccuracyVerdict.model_validate(data['accuracy']); self.assertFalse(accuracy_errors(accuracy,coverage,text,t,draft,candidate.state))
        audit=IssueAuditVerdict.model_validate(data['adjudicate']); self.assertFalse(assessment_errors(audit,accuracy.issues,text,t,draft,candidate.state))
        verdict=apply_assessments(audit,accuracy,t,draft,candidate.state,seg)
        self.assertEqual(len(verdict.issues),2); self.assertTrue(all(i.targets for i in verdict.issues))
        ids={i.kind:issue_id(i) for i in verdict.issues}; feature_names=[f.value for f in draft.fields if f.path==F+'name']
        budget=RecoveryBudget(); budget.remaining-=1  # 실제 최초 출력 길이 초과를 재현
        for n,round_ in enumerate(data['rounds'],1):
            plan=build_correction_plan(verdict,t,len(seg),draft,candidate.state,scoped=True)
            self.assertTrue(plan.allowed); budget.remaining-=1
            result=validate_semantic_correction(StructuredPatch.model_validate(round_['patch']),template=t,base=ProjectState(),
                draft=draft,previous_state=candidate.state,verdict=verdict,plan=plan,source=source,start=0,end=len(text),segments=seg,
                scoped=True,field_audit_required=True,revision=n,trace=None)
            self.assertFalse(result.errors); changes=actual_changes(draft,result.draft);self.assertEqual(changes,round_['changes'])
            review=RecheckVerdict.model_validate(round_['recheck'])
            # 구버전 로그의 중복 ID만 새 안정 ID에 맞춘다. 원문/변경/판단 내용은 수정하지 않는다.
            if n==1:
                review.issue_checks[1].issue_id=ids['relation']
            else:
                review.issue_checks=[review.issue_checks[0].model_copy(update={'issue_id':ids['relation']})]
            self.assertFalse(recheck_errors(review,verdict.issues,changes,text,t,result.draft,result.candidate.state,
                previous_draft=draft,previous_state=candidate.state))
            checked=merge_recheck(review,verdict.issues,changes,segments=seg,feature_names=feature_names)
            self.assertFalse(new_change_errors(verdict,checked,changes,t,draft,result.draft,segments=seg,strict=True))
            self.assertEqual([issue_id(i) for i in checked.issues],[ids['relation']] if n==1 else [])
            verdict,candidate,draft=checked,result.candidate,result.draft
        self.assertTrue(verdict.valid);self.assertEqual(budget.remaining,2)
        expected=json.loads(json.dumps(data['saved_json'])); row=next(r for r in expected['data_rules']['fields'] if r['name']=='시스템 감사 로그')
        self.assertEqual(row['related_features'],[]); row['related_features']=['FEAT-013']; self.assertEqual(t.export(candidate.state),expected)

    def test_actual_dependent_payload_increases_cap(self):
        payload={'source_text':self.text,'fields':self.template.fields,'identities':IDENTITIES}
        core,dependent=initial_partitions(payload)
        dependent['feature_catalog']=feature_catalog(StructuredDraft.model_validate(self.data['draft']))
        core=indexed_model_payload(core); dependent=indexed_model_payload(dependent)
        self.assertEqual(output_budget(core,review=False),16384)
        self.assertEqual(output_budget(dependent,review=False),32768)
        dependent['recovery_feedback']={'kind':'response_length'}
        self.assertEqual(output_budget(dependent,review=False),OUTPUT_LIMIT)

    def test_real_adjudication_fake_or_unrelated_quote_remains_held(self):
        candidate,draft=self.initial(); v=AccuracyVerdict.model_validate(self.data['accuracy'])
        for extra in ('존재하지 않는 근거','현재 원문과 무관한 999일 보관'):
            with self.subTest(extra=extra):
                a=IssueAuditVerdict.model_validate(self.data['adjudicate']);a.assessments[1].source_claim+=' / '+extra
                out=apply_assessments(a,v,self.template,draft,candidate.state,self.segments)
                self.assertEqual(issue_id(out.issues[1]),issue_id(v.issues[1]));self.assertFalse(out.issues[1].targets)
                self.assertEqual(issue_locations(out.issues[1]),tuple(v.issues[1].targets))
                self.assertNotIn((LINK,'시스템 감사 로그','upsert'),semantic_permissions(out,self.template,len(self.segments))[0])

class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.t=Template(ROOT/'templates'/'planning-template.json')
        self.text='신청 자료를 기록한다. 자료 보관 기능은 P0다. 자료 조회 기능은 P0다. 기록을 30일 보관한다.'
        self.seg=review_segments(self.text); self.source=Source(self.text)
        def f(p,k,v,n): return StructuredField(path=p,local_key=k,value=v,quotes=[self.seg[n]])
        self.d=StructuredDraft(fields=[f(F+'name','store','자료 보관',1),f(F+'name','read','자료 조회',2),
                                       f(D+'name','data','신청 자료',0),f(D+'required','data',False,0)])
        self.c,r=inspect_candidate(self.t,ProjectState(),self.d,self.source,0,len(self.text));self.assertFalse(r.issues);self.d=r.normalized
        self.rid=next(k for k,v in self.c.state.rows.items() if v.label=='신청 자료')
        self.i=self.relation()
    def relation(self,key='data',name='자료 보관',desc=None):
        return SemanticIssue(kind='relation',description=desc or f"'{name}' 기능 연결이 누락됨",source_indices=[0,1],
                             targets=[SemanticTarget(path=LINK,local_key=key,action='upsert')])
    def assessed(self,i=None,**updates):
        i=i or self.i; a=IssueAssessment(issue_id=issue_id(i),decision='confirmed',basis='entailed',source_indices=[0,1],
             current_claim='없음',source_claim=self.seg[0]+' / '+self.seg[1],locations=[CoverageTarget(path=D[:-1],item=self.rid)],reason='모의 근거')
        a=a.model_copy(update=updates)
        return apply_assessments(IssueAuditVerdict(assessments=[a]),StructuredVerdict(valid=False,issues=[i]),self.t,self.d,self.c.state,self.seg).issues[0]
    def test_multi_quote_and_single_quote(self):
        self.assertTrue(_source_claim_matches(self.seg[0],[0],self.seg,original_refs={0}))
        self.assertTrue(_source_claim_matches(self.seg[0]+' / '+self.seg[1],[0,1],self.seg,original_refs={0,1}))
        self.assertTrue(_source_claim_matches(self.seg[0]+'\n'+self.seg[1],[0,1],self.seg,original_refs={0,1}))
    def test_multi_quote_rejects_fake_unrelated_empty_or_out_of_range(self):
        for text,refs,original in [(self.seg[0]+' / 가짜',[0,1],{0,1}), (self.seg[0]+' / '+self.seg[2],[0,2],{0,1}),
                (self.seg[0]+' / / '+self.seg[1],[0,1],{0,1}),(self.seg[0],[0,99],{0}), (self.seg[2],[0,2],{0,1})]:
            with self.subTest(text=text,refs=refs): self.assertFalse(_source_claim_matches(text,refs,self.seg,original_refs=original))
    def test_empty_relation_needs_actual_same_row(self):
        self.assertEqual(self.assessed().targets,self.i.targets)
        self.assertFalse(self.assessed(locations=[]).targets)
        self.assertFalse(self.assessed(locations=[CoverageTarget(path=F[:-1],item='store')]).targets)
        self.assertFalse(self.assessed(self.relation(key='R9999')).targets)
    def test_false_is_not_empty(self):
        i=SemanticIssue(kind='classification',description='빈 값 주장',source_indices=[0,1],targets=[SemanticTarget(path=D+'required',local_key='data',action='upsert')])
        self.assertFalse(self.assessed(i).targets)
    def test_new_row_identity_required_and_existing_bad_ids_rejected(self):
        for key,kind,paths,expected in [('새 자료','classification',[D+'name',D+'purpose'],True),('새 자료','missing',[D[:-1]],True),
                                      ('R9999','classification',[D+'name'],False),('새 자료','relation',[LINK],False),
                                      ('새 자료','classification',[D+'purpose'],False)]:
            with self.subTest(key=key,kind=kind,paths=paths):
                i=SemanticIssue(kind=kind,description='새 행 검토',source_indices=[0,1],targets=[SemanticTarget(path=p,local_key=key,action='upsert') for p in paths])
                self.assertEqual(bool(self.assessed(i,locations=[]).targets),expected)
    def test_hold_stable_id_schema_and_permissions(self):
        held=hold_issue(self.i,'보류'); again=hold_issue(held,'재보류')
        self.assertEqual(issue_id(self.i),issue_id(held));self.assertEqual(issue_id(held),issue_id(again))
        self.assertEqual(issue_locations(again),tuple(self.i.targets));self.assertFalse(again.targets)
        self.assertNotIn('read_only_locations',SemanticIssue.model_json_schema()['properties'])
        self.assertNotIn('_held_targets',again.model_dump());self.assertEqual(issue_records([again])[0]['read_only_locations'],[{'path':LINK,'local_key':'data'}])
        self.assertEqual(unique_issues([self.i,held]),[held]);self.assertEqual(unique_issues([held,self.i]),[held])
        self.assertFalse(semantic_permissions(StructuredVerdict(valid=False,issues=[held]),self.t,len(self.seg))[0])
    def test_held_alias_normalizes_read_only_location_and_id(self):
        raw=self.relation(key=self.rid); held=hold_issue(raw,'보류'); v=StructuredVerdict(valid=False,issues=[held])
        normalized=normalize_semantic_verdict(v,self.d,self.t,self.c.state).issues[0]
        self.assertEqual(issue_id(normalized),issue_id(raw));self.assertFalse(normalized.targets)
        self.assertEqual(issue_locations(normalized)[0].local_key,'data');self.assertEqual(issue_locations(held)[0].local_key,self.rid)
    def test_same_relation_dedup_and_other_relation_retained(self):
        held=hold_issue(self.i,'보류'); repeated=self.relation(desc="기존 행에 '자료 보관' 기능 연결이 여전히 없음")
        other=self.relation(name='자료 조회'); unknown=self.relation(desc='기능 이름 불명확')
        diff_ref=self.relation(desc="'자료 보관' 별도 근거").model_copy(update={'source_indices':[0,3]})
        review=RecheckVerdict(valid=False,issues=[repeated,other,unknown,diff_ref],issue_checks=[PriorIssueCheck(issue_id=issue_id(held),status='unresolved',locations=[],reason='미해결')],change_checks=[])
        out=merge_recheck(review,[held],[],feature_names=['자료 보관','자료 조회']);self.assertEqual(len(out.issues),4)
        self.assertEqual(issue_id(out.issues[0]),issue_id(held)); self.assertFalse(out.issues[0].targets)
        self.assertIn(other,out.issues);self.assertIn(unknown,out.issues);self.assertIn(diff_ref,out.issues)
    def test_existing_link_resolution_requires_real_change(self):
        held=hold_issue(self.i,'보류'); v=RecheckVerdict(valid=True,issues=[],issue_checks=[PriorIssueCheck(issue_id=issue_id(held),status='resolved',locations=[],reason='해결')],change_checks=[])
        self.assertIn('semantic_recheck_resolution_without_change',recheck_errors(v,[held],[],self.text,self.t,self.d,self.c.state))
        change={'path':LINK,'local_key':'data','before':{'value':None,'mode':'set','feature_keys':['store'],'quotes':[self.seg[0]]},'after':{'value':None,'mode':'set','feature_keys':['store'],'quotes':[self.seg[1]]}}
        v.change_checks=[ChangeCheck(path=LINK,local_key='data',status='supported',source_indices=[1],reason='근거만 수정')]
        self.assertIn('semantic_recheck_resolution_without_value_change',recheck_errors(v,[held],[change],self.text,self.t,self.d,self.c.state))
        change['after']['feature_keys']=['store','read']; self.assertFalse(recheck_errors(v,[held],[change],self.text,self.t,self.d,self.c.state))
    def test_unrelated_link_change_cannot_resolve_named_missing_link(self):
        for key,ok in [('read',False),('store',True)]:
            with self.subTest(key=key):
                d=self.d.model_copy(deep=True);d.fields.append(StructuredField(path=LINK,local_key='data',value=None,feature_keys=[key],quotes=[self.seg[0],self.seg[1]]))
                c,r=inspect_candidate(self.t,ProjectState(),d,self.source,0,len(self.text));self.assertFalse(r.issues)
                changes=actual_changes(self.d,r.normalized)
                v=RecheckVerdict(valid=True,issues=[],issue_checks=[PriorIssueCheck(issue_id=issue_id(self.i),status='resolved',locations=[],reason='해결')],change_checks=[ChangeCheck(path=LINK,local_key='data',status='supported',source_indices=[0,1],reason='검토')])
                errors=recheck_errors(v,[self.i],changes,self.text,self.t,r.normalized,c.state,previous_draft=self.d,previous_state=self.c.state)
                self.assertEqual(not errors,ok)
                if not ok:self.assertIn('semantic_recheck_relation_not_added',errors)
    def test_diagnostic_context_restored_even_after_exception(self):
        processor=ExperimentPlanningProcessor(self.t); a=lambda *args:None; b=lambda *args:None
        processor.model._usage_trace=a
        with self.assertRaises(RuntimeError):
            with processor.model_diagnostics(b):
                self.assertIs(processor.model._usage_trace,b)
                with processor.model_diagnostics(None):self.assertIsNone(processor.model._usage_trace)
                self.assertIs(processor.model._usage_trace,b);raise RuntimeError('모의 실패')
        self.assertIs(processor.model._usage_trace,a)
    def test_usage_logged_before_truncated_response_is_rejected(self):
        events=[];usage=SimpleNamespace(input_tokens=10,output_tokens=20,cache_read_input_tokens=3,cache_creation_input_tokens=2)
        rt=runtime_for(lambda **kwargs:claude_message('{',model=kwargs['model'],stop_reason='max_tokens',usage=usage))
        with self.assertRaises(ModelError) as err:rt.request({'review_phase':'accuracy'},'system','task',Result,review=True,trace=lambda e,d:events.append((e,d)))
        self.assertEqual(err.exception.kind,'response_length');data=dict(events);self.assertEqual(data['token_usage']['model'],DEFAULT_REVIEW_MODEL)
        self.assertEqual(data['token_usage']['max_tokens'],data['claude_request']['max_tokens']);self.assertEqual(data['token_usage']['total_tokens'],35)
        self.assertEqual(data['token_usage']['review_phase'],'accuracy');self.assertEqual(data['token_usage']['stop_reason'],'max_tokens')
    def test_global_five_retries_and_stage_two_limit(self):
        budget=RecoveryBudget();self.assertEqual(MAX_EXTRA_ATTEMPTS,5);self.assertEqual(MAX_STAGE_ATTEMPTS,2)
        for n in range(6):
            calls=[]
            def model(p):
                calls.append(p)
                if len(calls)==1:raise ModelError('모의 오류',kind='response_length')
                return Result(count=1,text='정상')
            if n<5:self.assertEqual(run_model_stage(model,{},Result,'test',budget=budget).count,1);self.assertEqual(len(calls),2)
            else:
                with self.assertRaises(ModelError):run_model_stage(model,{},Result,'test',budget=budget)
                self.assertEqual(len(calls),1)
            self.assertEqual(budget.remaining,max(0,4-n))

if __name__=='__main__':unittest.main()
