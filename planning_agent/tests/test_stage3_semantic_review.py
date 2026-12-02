"""3단계의 검토 분리, 근거, 교정 권한, 회귀 차단 검사.
모의 모델과 실제 Python 검증 경로를 사용한다. 실시간 LLM의 의미 판단 자체는 검증하지 않는다.
"""
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from core.model_runtime import RecoveryBudget, ModelError
from core.planning_logic import Source, review_segments
from core.planning_schema import Template, ProjectState, IDENTITIES, CoverageTarget, validate_state
from core.object_contract import typed_contract, to_patch
from extraction.structured_initial import (
    StructuredDraft, StructuredField, StructuredPatch, StructuredPatchTarget,
    StructuredVerdict, SemanticIssue, SemanticTarget, inspect_candidate, apply_patch,
    semantic_permissions, semantic_clear_targets, normalize_semantic_nulls,
    normalize_semantic_removal_paths, filter_semantic_patch, preserve_missing_values, ingest_initial,
)
from extraction.structured_contracts import CoverageVerdict, AuditedCoverage, AuditedFact, AccuracyVerdict, MissingCheck, RecheckVerdict, PriorIssueCheck, ChangeCheck, issue_id, issue_records
from extraction.semantic_reviewer import review_phases, coverage_errors, coverage_ledger, accuracy_errors, combine_reviews, recheck_errors, merge_recheck
from extraction.semantic_references import candidate_aliases, candidate_rows, review_draft
from extraction.semantic_correction import restrict_permissions, ungrounded_sensitive_targets, missing_scalar_overwrites, actual_changes
from extraction.semantic_validator import new_change_errors
from tests.test_stage2_slot_extraction import (load_adapter, attach_claude_client, decode_claude_payload, assert_wire_contract, claude_message)

TEMPLATE=Path(__file__).resolve().parents[1]/'templates'/'planning-template.json'
SUMMARY='overview.summary'; POLICY='policies.eligibility_and_permissions'; STORAGE='data_rules.storage_and_management'
F='release_scope.features.'; D='data_rules.fields.'; S='user_experience.screens.'
TEXT='자료 신청 서비스다. 회원만 이용한다. 기록은 30일 보관한다. 자료 신청 기능은 P0다. 장비 담당자는 상태를 변경한다.'
SEG=review_segments(TEXT)
LONG=TEXT+' '+('참고 제목. '*35)


def field(path,value,index=0,key=None,*,quotes=None,refs=()):
    return StructuredField(path=path,local_key=key,value=value,quotes=[SEG[index]] if quotes is None else quotes,feature_keys=list(refs))


def issue(path,key=None,kind='missing',index=1,action='upsert',description=None):
    return SemanticIssue(kind=kind,description=description or path+'@'+str(key),source_indices=[] if index is None else [index],
                         targets=[SemanticTarget(path=path,local_key=key,action=action)])


def verdict(*issues):
    return StructuredVerdict(valid=not issues,issues=list(issues))


def fact(description,disposition='represented',targets=(),indices=()):
    return AuditedFact(description=description,disposition=disposition,targets=list(targets),reason='모의 검토 근거',issue_indices=list(indices))


def loc(path,key=None):
    return CoverageTarget(path=path,item=key)


def coverage_from_request(request, issues=()):
    # 테스트 시나리오에서 원문 번호 및 실제 후보 위치를 연결한다. 모델의 의미 판단을 모의한 값이다.
    entries=[]
    for seg in request['source_segments']:
        i=seg['index']; related=[j for j,err in enumerate(issues) if err.kind=='missing' and i in err.source_indices]
        if related:
            facts=[fact(issues[j].description,'unresolved',indices=[j]) for j in related]
        else:
            targets=[loc(f['path'],f['local_key']) for f in request['current_draft'] if i in f['source_refs']]
            facts=[fact(seg['text'],'represented' if targets else 'not_requirement',targets=targets)]
        entries.append(AuditedCoverage(source_ref=i,facts=facts))
    return CoverageVerdict(valid=not issues,issues=list(issues),coverage=entries)


def recheck_response(request, statuses=None, issues=(), bad=()):
    statuses=statuses or {}
    ic=[PriorIssueCheck(issue_id=err['issue_id'],status=statuses.get(err['issue_id'],'resolved'),locations=[],reason='모의 이전 오류 검증')
        for err in request['previous_issues']]
    checks=[]
    for ch in request['previous_changes']:
        k=(ch['path'],ch['local_key']); after=ch['after']; refs=[]
        if after:
            refs=[s['index'] for s in request['source_segments'] if any(q in s['text'] for q in after['quotes'])]
        checks.append(ChangeCheck(path=k[0],local_key=k[1],status='unsupported' if k in bad else 'supported',source_indices=refs,reason='모의 변경 검증'))
    return RecheckVerdict(valid=not issues,issues=list(issues),issue_checks=ic,change_checks=checks)


class SemanticStrategyTests(unittest.TestCase):
    def setUp(self):
        self.template=Template(TEMPLATE); self.base=ProjectState()
        self.draft=StructuredDraft(fields=[field(SUMMARY,'자료 신청 서비스'),field(STORAGE,SEG[2],2),
            field(F+'name','자료 신청',3,'apply'),field(F+'priority','P0',3,'apply')])
        self.source=Source(TEXT); self.missing=issue(POLICY)
        self.candidate,self.report=self.inspect(self.draft)
        self.assertFalse(self.report.issues)

    def inspect(self,draft,text=TEXT,base=None):
        return inspect_candidate(self.template,base or self.base,draft,Source(text),0,len(text))

    def request(self,draft=None,text=TEXT):
        draft=draft or self.draft
        return {'source_segments':[{'index':i,'text':t} for i,t in enumerate(review_segments(text))],
                'current_draft':review_draft(draft,review_segments(text))}

    def coverage(self,*issues):
        return coverage_from_request(self.request(),issues)

    def cover_errors(self,response,**kwargs):
        return coverage_errors(response,TEXT,self.template,self.draft,self.candidate.state,**kwargs)

    def scope(self,review,draft=None):
        draft=draft or self.draft
        allowed,_=semantic_permissions(review,self.template,len(SEG),draft=draft,existing_state=self.candidate.state)
        return restrict_permissions(review,self.template,len(SEG),draft,self.candidate.state,allowed)

    def test_short_and_long_review_plans(self):
        self.assertEqual(review_phases(TEXT),('combined',));self.assertEqual(review_phases(LONG),('coverage','accuracy'))
        self.assertEqual(review_phases('문장' * 1500),('coverage','accuracy'))

    def test_every_source_segment_and_missing_fact_linked(self):
        response=self.coverage(self.missing)
        self.assertFalse(self.cover_errors(response,coverage_only=True))
        ledger=coverage_ledger(response)
        self.assertEqual({f['source_ref'] for f in ledger},set(range(len(SEG))))
        self.assertEqual(ledger[1]['issue_ids'],[issue_id(self.missing)])

    def test_multiple_facts_in_one_segment(self):
        v=self.coverage(self.missing);v.coverage[0].facts.append(fact('같은 문장의 별도 사실',targets=[loc(SUMMARY)]))
        self.assertFalse(self.cover_errors(v));self.assertEqual(len(coverage_ledger(v)),len(SEG)+1)

    def test_missing_duplicate_and_invalid_coverage_indices(self):
        for mutate in (lambda x:x.coverage.pop(),lambda x:x.coverage.append(x.coverage[0]),lambda x:setattr(x.coverage[0],'source_ref',99)):
            with self.subTest(mutate=mutate):
                r=self.coverage();mutate(r);self.assertTrue(self.cover_errors(r))

    def test_unresolved_fact_without_matching_issue_rejected(self):
        r=self.coverage(self.missing);r.coverage[1].facts[0].issue_indices=[]
        self.assertIn('coverage_unresolved_without_unique_issue',self.cover_errors(r))

    def test_unlinked_missing_issue_rejected(self):
        r=self.coverage();r.issues=[self.missing];r.valid=False
        self.assertIn('coverage_missing_issue_without_fact',self.cover_errors(r))

    def test_represented_fact_cannot_point_to_nonexistent_field(self):
        r=self.coverage();r.coverage[0].facts[0].targets=[loc(D+'name','없는 행')]
        self.assertTrue(any(e.startswith('coverage_unknown_target') for e in self.cover_errors(r)))

    def test_same_fact_cannot_be_both_represented_and_missing(self):
        r=self.coverage(self.missing);r.coverage[1].facts[0].disposition='represented';r.coverage[1].facts[0].targets=[loc(SUMMARY)]
        self.assertIn('coverage_represented_or_nonrequirement_has_issue',self.cover_errors(r))

    def test_bad_source_ref_or_wrong_phase_kind_rejected(self):
        r=self.coverage(issue(POLICY,kind='unsupported',index=99))
        errors=self.cover_errors(r,coverage_only=True)
        self.assertIn('semantic_issue_invalid_source_index',errors);self.assertIn('semantic_coverage_wrong_issue_kind',errors)

    def test_explicit_undecided_not_false_error(self):
        r=self.coverage();r.coverage[4].facts=[fact('미정 결정','undecided')]
        self.assertFalse(self.cover_errors(r))

    def test_existing_location_counters_false_missing(self):
        missing=issue(F[:-1],'state',index=4);coverage=self.coverage(missing)
        a=AccuracyVerdict(valid=True,issues=[],missing_checks=[MissingCheck(issue_id=issue_id(missing),status='represented',locations=[loc(SUMMARY)],reason='이미 다른 필드에 존재한다는 모의 판정')])
        self.assertFalse(accuracy_errors(a,coverage,TEXT,self.template,self.draft,self.candidate.state))
        self.assertTrue(combine_reviews(coverage,a).valid)
        a.missing_checks[0].locations=[loc(D+'name','없는 데이터')]
        self.assertIn('semantic_missing_check_unrepresented_location',accuracy_errors(a,coverage,TEXT,self.template,self.draft,self.candidate.state))

    def test_missing_decision_must_cover_all_ids(self):
        c=self.coverage(self.missing);a=AccuracyVerdict(valid=True,issues=[],missing_checks=[])
        self.assertIn('semantic_missing_checks_incomplete',accuracy_errors(a,c,TEXT,self.template,self.draft,self.candidate.state))

    def test_uncertain_missing_never_gets_write_permission(self):
        c=self.coverage(self.missing);a=AccuracyVerdict(valid=True,issues=[],missing_checks=[MissingCheck(issue_id=issue_id(self.missing),status='uncertain',locations=[],reason='근거 불충분')])
        combined=combine_reviews(c,a);self.assertFalse(combined.valid);self.assertFalse(combined.issues[0].targets);self.assertFalse(self.scope(combined))

    def test_true_classification_remains_after_false_missing_decision(self):
        missing=issue(F[:-1],'state',index=4);c=self.coverage(missing)
        actual=issue(F+'behavior_and_value','state',kind='classification',index=4)
        a=AccuracyVerdict(valid=False,issues=[actual],missing_checks=[MissingCheck(issue_id=issue_id(missing),status='represented',locations=[loc(SUMMARY)],reason='다른 위치에 정보가 있음')])
        self.assertEqual(combine_reviews(c,a).issues,[actual])

    def test_feature_links_read_only_view_and_key_mapping(self):
        draft=StructuredDraft(fields=[*self.draft.fields,field(S+'screen_or_step','신청 화면',3,'screen'),field(S+'related_features',None,3,'screen',refs=['apply'])])
        candidate,report=self.inspect(draft);self.assertFalse(report.issues)
        view=review_draft(report.normalized,SEG);link=next(f for f in view if f['path']==S+'related_features')
        self.assertEqual(link['value'],['apply']);self.assertEqual(link['feature_keys'],['apply'])
        self.assertIsNone(next(f for f in report.normalized.fields if f.path==S+'related_features').value)
        self.assertTrue(any(r['local_keys']==['apply'] and r['public_id']=='FEAT-001' for r in candidate_rows(report.normalized,candidate.state)))

    def test_parent_row_only_gets_core_feature_scope(self):
        v=verdict(issue(F[:-1],'state',index=4));allowed=self.scope(v)
        self.assertEqual(allowed,{(F+'name','state','upsert'),(F+'behavior_and_value','state','upsert')})

    def test_new_data_row_requires_explicit_optional_metadata(self):
        v=verdict(issue(D[:-1],'audit',index=2));self.assertEqual(self.scope(v),{(D+'name','audit','upsert'),(D+'purpose','audit','upsert')})

    def test_explicit_priority_and_related_fields_permitted(self):
        v=verdict(issue(F[:-1],'state',index=4),issue(F+'priority','state',index=3),issue(D+'related_features','audit',kind='relation',index=3))
        self.assertIn((F+'priority','state','upsert'),self.scope(v));self.assertIn((D+'related_features','audit','upsert'),self.scope(v))

    def test_missing_issue_cannot_delete_existing_value(self):
        self.assertFalse(self.scope(verdict(issue(STORAGE,action='remove'))))
        self.assertIn((STORAGE,None,'remove'),self.scope(verdict(issue(STORAGE,kind='unsupported',action='remove',index=None))))

    def test_sensitive_metadata_requires_authorized_source(self):
        v=verdict(issue(F+'priority','state',index=3));good=field(F+'priority','P0',3,'state');bad=field(F+'priority','P0',4,'state')
        self.assertFalse(ungrounded_sensitive_targets(StructuredPatch(upsert=[good]),v,self.template,SEG))
        self.assertEqual(ungrounded_sensitive_targets(StructuredPatch(upsert=[bad]),v,self.template,SEG),{(bad.path,bad.local_key)})

    def test_priority_literal_not_in_claim_evidence_blocked(self):
        v=verdict(issue(F+'priority','state',index=4));bad=field(F+'priority','P0',4,'state')
        self.assertTrue(ungrounded_sensitive_targets(StructuredPatch(upsert=[bad]),v,self.template,SEG))

    def test_missing_cannot_overwrite_existing_priority_or_identity(self):
        p=field(F+'priority','P1',3,'apply');n=field(F+'name','다른 기능',3,'apply')
        v=verdict(issue(p.path,'apply',index=3),issue(n.path,'apply',index=3))
        self.assertEqual(missing_scalar_overwrites(self.draft,StructuredPatch(upsert=[p,n]),v,self.template,len(SEG)),{(p.path,'apply'),(n.path,'apply')})
        self.assertFalse(missing_scalar_overwrites(self.draft,StructuredPatch(upsert=[p]),verdict(issue(p.path,'apply',kind='distorted',index=3)),self.template,len(SEG)))

    def test_unsupported_priority_can_clear_without_evidence(self):
        v=verdict(issue(F+'priority','apply',kind='unsupported',index=None));allowed=self.scope(v)
        clears=semantic_clear_targets(self.draft,allowed,v,self.template,len(SEG));self.assertEqual(clears,{(F+'priority','apply')})
        raw=StructuredPatch(upsert=[field(F+'priority',None,key='apply',quotes=[])])
        patch,_,removed=normalize_semantic_nulls(self.draft,raw,allowed,v,self.template,len(SEG))
        self.assertEqual(removed,clears);self.assertEqual(patch.remove,[StructuredPatchTarget(path=F+'priority',local_key='apply')])

    def test_unsupported_multi_item_done_criteria_not_implicitly_cleared(self):
        path=F+'done_criteria';draft=StructuredDraft(fields=[*self.draft.fields,field(path,['정상 조건','잘못된 조건'],3,'apply')])
        v=verdict(issue(path,'apply',kind='unsupported',index=None));allowed=self.scope(v,draft)
        self.assertFalse(semantic_clear_targets(draft,allowed,v,self.template,len(SEG)))

    def test_repeated_removal_path_requires_exact_existing_authorized_target(self):
        path=F+'done_criteria';draft=StructuredDraft(fields=[*self.draft.fields,field(path,['조건'],3,'apply')]);raw=StructuredPatch(remove=[StructuredPatchTarget(path=path+'.done_criteria',local_key='apply')])
        allowed={(path,'apply','remove')}
        self.assertEqual(normalize_semantic_removal_paths(raw,draft,allowed,self.template).remove[0].path,path)
        self.assertEqual(normalize_semantic_removal_paths(raw,draft,set(),self.template),raw)
        self.assertEqual(normalize_semantic_removal_paths(raw,self.draft,allowed,self.template),raw)

    def test_exact_text_overlap_keeps_conditions_and_evidence(self):
        old=field(STORAGE,'기록은 보관한다. 30일 후 삭제한다.',2);new=field(STORAGE,'30일 후 삭제한다. 미완료 기록은 삭제하지 않는다.',2)
        draft=StructuredDraft(fields=[old]);v=verdict(issue(STORAGE,index=2))
        merged=preserve_missing_values(draft,StructuredPatch(upsert=[new]),v,self.template,len(SEG))
        self.assertEqual(merged.upsert[0].value,old.value+'\n미완료 기록은 삭제하지 않는다.')

    def test_new_unsupported_on_changed_field_rejected_not_unrelated_existing_error(self):
        new=field(POLICY,SEG[1],1);after=apply_patch(self.draft,StructuredPatch(upsert=[new]));changes=actual_changes(self.draft,after)
        bad=issue(POLICY,kind='unsupported',index=1);unrelated=issue(STORAGE,kind='distorted',index=2)
        errors=new_change_errors(verdict(self.missing),verdict(bad,unrelated),changes,self.template,self.draft,after,strict=True,segments=SEG)
        self.assertEqual([e[0] for e in errors],[bad]);self.assertEqual(errors[0][1],{(POLICY,None)})

    def test_unchanged_link_can_be_affected_by_feature_identity_change(self):
        draft=StructuredDraft(fields=[*self.draft.fields,field(S+'screen_or_step','신청 화면',3,'screen'),field(S+'related_features',None,3,'screen',refs=['apply'])])
        after=apply_patch(draft,StructuredPatch(upsert=[field(F+'name','다른 이름',3,'apply')]))
        bad=issue(S+'related_features','screen',kind='relation',index=3)
        self.assertEqual(new_change_errors(verdict(self.missing),verdict(bad),actual_changes(draft,after),self.template,draft,after)[0][1],{(F+'name','apply')})

    def test_recheck_missing_prior_or_change_receipt_rejected(self):
        after=apply_patch(self.draft,StructuredPatch(upsert=[field(POLICY,SEG[1],1)]));candidate,_=self.inspect(after);changes=actual_changes(self.draft,after)
        r=RecheckVerdict(valid=True,issues=[],issue_checks=[],change_checks=[])
        errors=recheck_errors(r,[self.missing],changes,TEXT,self.template,after,candidate.state)
        self.assertIn('semantic_recheck_issue_checks_incomplete',errors);self.assertIn('semantic_recheck_change_checks_incomplete',errors)

    def test_recheck_unresolved_prior_not_silently_removed(self):
        r=RecheckVerdict(valid=True,issues=[],issue_checks=[PriorIssueCheck(issue_id=issue_id(self.missing),status='unresolved',locations=[],reason='아직 해결하지 않음')],change_checks=[])
        self.assertEqual(merge_recheck(r,[self.missing],[]).issues,[self.missing])

    def test_recheck_cannot_resolve_without_related_change(self):
        after=apply_patch(self.draft,StructuredPatch(upsert=[field('user_problem.current_method','변경',0)]));candidate,_=self.inspect(after);changes=actual_changes(self.draft,after)
        r=recheck_response({'previous_issues':issue_records([self.missing]),'previous_changes':changes,'source_segments':self.request()['source_segments']})
        self.assertIn('semantic_recheck_resolution_without_change',recheck_errors(r,[self.missing],changes,TEXT,self.template,after,candidate.state))

    def test_false_positive_cannot_use_newly_created_location(self):
        after=apply_patch(self.draft,StructuredPatch(upsert=[field(POLICY,SEG[1],1)]));candidate,_=self.inspect(after);changes=actual_changes(self.draft,after)
        r=recheck_response({'previous_issues':issue_records([self.missing]),'previous_changes':changes,'source_segments':self.request()['source_segments']})
        r.issue_checks[0].status='false_positive';r.issue_checks[0].locations=[loc(POLICY)]
        errors=recheck_errors(r,[self.missing],changes,TEXT,self.template,after,candidate.state,previous_draft=self.draft,previous_state=self.candidate.state)
        self.assertIn('semantic_recheck_false_positive_new_location',errors)

    def test_indexed_semantic_patch_conversion_and_structural_contract(self):
        _,schema=typed_contract(self.template.fields,IDENTITIES,indexed=True)
        obj=schema.model_validate({'remove':[],'upsert':{'sections':[{'section':'policies','facts':[{'field':'eligibility_and_permissions','value':SEG[1],'quotes':[],'source_refs':[1],'mode':'set'}]}],'rows':[]}})
        patch=to_patch(obj,self.draft,source_text=TEXT);self.assertEqual(patch.upsert[0].quotes,[SEG[1]])
        obj.upsert.sections[0].facts[0].source_refs=[99]
        with self.assertRaisesRegex(ValueError,'invalid_initial_source_ref'):to_patch(obj,self.draft,source_text=TEXT)
        _,legacy=typed_contract(self.template.fields,IDENTITIES)
        self.assertNotIn('source_refs',json.dumps(legacy.model_json_schema()))


class SemanticFlowTests(unittest.TestCase):
    def setUp(self):
        self.template=Template(TEMPLATE); self.base=ProjectState();self.draft=StructuredDraft(fields=[field(SUMMARY,'자료 신청 서비스'),field(STORAGE,SEG[2],2)])
        self.missing=issue(POLICY);self.fixed=field(POLICY,SEG[1],1)

    def flow(self,review,correct=None,*,text=TEXT,budget=4,draft=None):
        self.calls=[];self.events=[];counter=RecoveryBudget(budget)
        def r(req):self.calls.append(('review',req));return review(req)
        def c(req):self.calls.append(('correct',req));return correct(req) if correct else self.fail('불필요한 교정')
        model=SimpleNamespace(supports_scoped_semantic_review=True,structured_extract=lambda _:draft or self.draft,structured_review=r,structured_correct=c)
        result=ingest_initial(SimpleNamespace(model=model,template=self.template,fields=self.template.fields),self.base,text,'fixture.txt',budget=counter,trace=lambda e,d:self.events.append((e,d)))
        validate_state(self.template,result.state);self.assertEqual(self.base,ProjectState());self.assertGreaterEqual(counter.remaining,0)
        return result,counter

    def phases(self):return [r.get('review_phase','correct') for _,r in self.calls]

    def test_clean_short_review_one_call_and_no_budget_use(self):
        result,budget=self.flow(lambda req:coverage_from_request(req));self.assertTrue(result.source_review_verified);self.assertEqual(self.phases(),['combined']);self.assertEqual(budget.remaining,4)

    def test_clean_long_review_two_calls_with_same_full_context(self):
        def review(req):
            if req['review_phase']=='coverage':return coverage_from_request(req)
            self.assertEqual(req['review_phase'],'accuracy');self.assertEqual(len(req['coverage_ledger']),len(review_segments(LONG)));return AccuracyVerdict(valid=True,issues=[],missing_checks=[])
        result,budget=self.flow(review,text=LONG);self.assertTrue(result.source_review_verified);self.assertEqual(self.phases(),['coverage','accuracy']);self.assertEqual(budget.remaining,4)
        self.assertEqual(self.calls[0][1]['candidate_json'],self.calls[1][1]['candidate_json']);self.assertEqual(self.calls[0][1]['source_segments'],self.calls[1][1]['source_segments'])

    def test_accuracy_retry_does_not_repeat_coverage(self):
        n=0
        def review(req):
            nonlocal n
            if req['review_phase']=='coverage':return coverage_from_request(req)
            n+=1
            if n==1:raise ModelError('일시 오류',kind='connection')
            return AccuracyVerdict(valid=True,issues=[],missing_checks=[])
        result,budget=self.flow(review,text=LONG);self.assertTrue(result.source_review_verified);self.assertEqual(self.phases(),['coverage','accuracy','accuracy']);self.assertEqual(budget.remaining,3)

    def test_invalid_coverage_cannot_be_finalized(self):
        def review(req):return CoverageVerdict(valid=True,issues=[],coverage=[])
        result,budget=self.flow(review,budget=1);self.assertTrue(result.review_blocked);self.assertEqual(budget.remaining,0);self.assertEqual(self.phases(),['combined','combined'])

    def test_correct_then_changed_receipts_then_full_verification(self):
        def review(req):
            if req['review_phase']=='recheck':return recheck_response(req)
            return coverage_from_request(req,[self.missing] if req['verification_kind']=='initial' else [])
        result,budget=self.flow(review,lambda _:StructuredPatch(upsert=[self.fixed]));self.assertTrue(result.source_review_verified);self.assertEqual(self.phases(),['combined','correct','recheck','combined']);self.assertEqual(budget.remaining,3)
        self.assertEqual(result.state.cells[STORAGE],self.template_state(self.draft).cells[STORAGE])

    def template_state(self,draft):
        return inspect_candidate(self.template,ProjectState(),draft,Source(TEXT,name='fixture.txt'),0,len(TEXT))[0].state

    def test_long_false_missing_no_new_feature_created(self):
        # 기존 정책에 있는 권한을 새로운 독립 기능 누락으로 판단한 상황을 재현한다.
        policy=field(POLICY,SEG[4],4);draft=StructuredDraft(fields=[*self.draft.fields,policy]);missing=issue(F[:-1],'state',index=4)
        def review(req):
            if req['review_phase']=='coverage':return coverage_from_request(req,[missing])
            return AccuracyVerdict(valid=True,issues=[],missing_checks=[MissingCheck(issue_id=req['missing_issues'][0]['issue_id'],status='represented',locations=[loc(POLICY)],reason='정책에 동일 권한 존재')])
        result,budget=self.flow(review,text=LONG,draft=draft);self.assertTrue(result.source_review_verified);self.assertFalse(result.state.rows);self.assertEqual(self.phases(),['coverage','accuracy']);self.assertEqual(budget.remaining,4)

    def test_unapproved_new_feature_metadata_filtered_but_core_retained(self):
        missing=issue(F[:-1],'state',index=4)
        patch=StructuredPatch(upsert=[field(F+'name','상태 변경',4,'state'),field(F+'behavior_and_value',SEG[4],4,'state'),field(F+'priority','P0',4,'state'),field(F+'included_in_release',True,4,'state'),field(F+'done_criteria',['상태 변경 가능'],4,'state')])
        def review(req):
            if req['review_phase']=='recheck':return recheck_response(req)
            return coverage_from_request(req,[missing] if req['verification_kind']=='initial' else [])
        result,_=self.flow(review,lambda _:patch);self.assertTrue(result.source_review_verified)
        row=self.template.export(result.state)['release_scope']['features'][0];self.assertEqual(row['name'],'상태 변경');self.assertIsNone(row['priority']);self.assertIsNone(row['included_in_release']);self.assertEqual(row['done_criteria'],[])
        ignored=next(d['ignored_targets'] for e,d in self.events if e=='structured_semantic_scope_filtered');self.assertEqual(len(ignored),3)

    def test_new_error_in_patch_rolls_back_even_if_old_error_resolved(self):
        bad=issue(POLICY,kind='unsupported',index=1)
        def review(req):
            if req['review_phase']=='recheck':return recheck_response(req,issues=[bad])
            return coverage_from_request(req,[self.missing])
        result,budget=self.flow(review,lambda _:StructuredPatch(upsert=[self.fixed]),budget=1)
        self.assertTrue(result.review_blocked);self.assertNotIn(POLICY,result.state.cells);self.assertEqual(budget.remaining,0)
        self.assertTrue(any(e=='structured_semantic_patch_rejected' and d['reason']=='new_changed_field_error' for e,d in self.events))

    def test_new_unrelated_preexisting_issue_does_not_discard_good_change(self):
        unrelated=issue(STORAGE,kind='distorted',index=2)
        def review(req):
            if req['review_phase']=='recheck':return recheck_response(req,issues=[unrelated])
            return coverage_from_request(req,[self.missing])
        result,budget=self.flow(review,lambda _:StructuredPatch(upsert=[self.fixed]),budget=1)
        self.assertTrue(result.review_blocked);self.assertEqual(result.state.cells[POLICY].value,SEG[1]);self.assertIn(unrelated.description,result.reviews)

    def test_partial_semantic_regression_rechecks_only_safe_independent_patch(self):
        extra=issue('user_problem.target_users',index=4);bad=issue(extra.targets[0].path,kind='unsupported',index=4)
        patch=StructuredPatch(upsert=[self.fixed,field(extra.targets[0].path,'잘못된 사용자',4)])
        def review(req):
            if req['review_phase']!='recheck':return coverage_from_request(req,[self.missing,extra])
            if len(req['previous_changes'])==2:return recheck_response(req,issues=[bad])
            return recheck_response(req,statuses={issue_id(extra):'unresolved'})
        result,budget=self.flow(review,lambda _:patch,budget=2)
        self.assertTrue(result.review_blocked);self.assertEqual(result.state.cells[POLICY].value,SEG[1]);self.assertNotIn(extra.targets[0].path,result.state.cells);self.assertIn(extra.description,result.reviews);self.assertEqual(budget.remaining,0)
        self.assertTrue(any(e=='structured_semantic_regression_partial' for e,_ in self.events))

    def test_unsupported_change_receipt_blocks_even_without_issue(self):
        def review(req):
            if req['review_phase']=='recheck':return recheck_response(req,bad=[(POLICY,None)])
            return coverage_from_request(req,[self.missing])
        result,_=self.flow(review,lambda _:StructuredPatch(upsert=[self.fixed]),budget=1)
        self.assertTrue(result.review_blocked);self.assertNotIn(POLICY,result.state.cells)

    def test_correct_failure_uses_remaining_shared_budget(self):
        count=0
        def correct(req):
            nonlocal count
            count+=1
            if count<=2:return StructuredPatch(upsert=[field(POLICY,'회원만 이용',quotes=['원문에 없는 문장'])])
            self.assertIn('previous_rejected_correction',req);return StructuredPatch(upsert=[self.fixed])
        def review(req):
            if req['review_phase']=='recheck':return recheck_response(req)
            return coverage_from_request(req,[self.missing] if req['verification_kind']=='initial' else [])
        result,budget=self.flow(review,correct,budget=4)
        self.assertTrue(result.source_review_verified);self.assertEqual(count,3);self.assertEqual(budget.remaining,1)
        self.assertTrue(any(e=='structured_semantic_retry_remaining_budget' for e,_ in self.events))

    def test_final_full_review_failure_preserves_prepatch_candidate(self):
        def review(req):
            if req['review_phase']=='recheck':return recheck_response(req)
            if req['verification_kind']=='final':raise ModelError('최종 호출 실패',kind='request_rejected')
            return coverage_from_request(req,[self.missing])
        result,_=self.flow(review,lambda _:StructuredPatch(upsert=[self.fixed]));self.assertTrue(result.review_blocked);self.assertNotIn(POLICY,result.state.cells)

    def test_actual_claude_adapter_uses_indexed_correction_and_phase_schema(self):
        Adapter=load_adapter();model=Adapter();calls=[]
        def parse(**kwargs):
            from core.object_contract import typed_contract
            req=decode_claude_payload(kwargs)
            if req.get('repair_kind')=='semantic':
                _, schema=typed_contract(self.template.fields, IDENTITIES, indexed=True)
                self.assertEqual(kwargs['model'], 'claude-sonnet-5-5')
                raw={'remove':[],'upsert':{'sections':[{'section':'policies','facts':[{'field':'eligibility_and_permissions','value':SEG[1],'quotes':[],'source_refs':[1],'mode':'set'}]}],'rows':[]}}
            else:
                schema=AccuracyVerdict
                self.assertEqual(kwargs['model'], 'claude-opus-5-5')
                raw={'valid':True,'issues':[],'missing_checks':[]}
            assert_wire_contract(self, kwargs, schema)
            calls.append((req,schema));schema.model_validate(raw)
            return claude_message(json.dumps(raw,ensure_ascii=False))
        attach_claude_client(model, parse)
        payload={'source_text':TEXT,'fields':self.template.fields,'identities':IDENTITIES,'previous_draft':self.draft.model_dump(mode='json'),'repair_kind':'semantic'}
        patch=model.structured_correct(payload);self.assertEqual(patch.upsert[0].quotes,[SEG[1]]);self.assertNotIn('source_text',calls[0][0]);self.assertEqual(calls[0][0]['source_segments'][1]['index'],1)
        self.assertIsInstance(model.structured_review({'review_phase':'accuracy'}),AccuracyVerdict)


if __name__=='__main__':unittest.main()
