"""필수 사용자 확인 및 제안 승인 경계의 오프라인 회귀 검사."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from core.planning_schema import (Template, ProjectState, Cell, Row, Question, Target,
    AdvisoryDraft, SuggestedCompletion, SuggestedTechnology, CompletionReview, REVIEW_VERSION,
    ensure_public_ids, validate_state)
from core.planning_logic import TurnResult
from core.model_runtime import RecoveryBudget
from questions.required_check import (missing_candidates, missing_required_proposals, requirement_sufficient,
    essential_fallback_questions, register_questions, question_key, record_required, resolve_satisfied_questions)
from questions.question_policy import validate_queue_tiers, termination_readiness
from questions.simple_questions import QueueTier
from proposals.proposal_flow import (proposal_ready, planning_ready, handoff_status, digest, check_draft,
    create_proposal, apply_decision, pending_batch, record_source_review, invalidate_stale)

TEMPLATE=Path(__file__).resolve().parents[1]/'templates'/'planning-template.json'
F='release_scope.features.'
P='release_scope.supported_platforms'


def ready_state(template):
    # 특정 업무 도메인에 의존하지 않는 가상 요구사항을 구성한다.
    s=ProjectState(rows={'R0001':Row(path='release_scope.features',label='기록 생성'),
                         'R0002':Row(path='release_scope.features',label='기록 내보내기')})
    values={'overview.summary':'기록 누락 방지','user_problem.target_users':'담당자',P:['PC 브라우저'],
        F+'name@R0001':'기록 생성',F+'behavior_and_value@R0001':'담당자가 기록을 생성한다.',
        F+'included_in_release@R0001':True,F+'name@R0002':'기록 내보내기',F+'included_in_release@R0002':False}
    s.cells={k:Cell(value=v,evidence=[]) for k,v in values.items()}
    ensure_public_ids(s);validate_state(template,s)
    s.source_review_status='verified';s.source_review_digest=digest(template.export(s));s.source_review_version=REVIEW_VERSION
    return s


def draft_for(state, document):
    missing=missing_required_proposals(document)
    # v18.55: the same browser fixture needs a UI and persistent storage.
    # Do not treat the previous SQLite-only mock as a sufficient browser stack.
    from core.technology_policy import missing_technology_areas
    choices={'database':('SQLite','DB','기록 저장'), 'frontend':('React','frontend','브라우저 UI'),
             'backend':('FastAPI','backend','서버 API'), 'implementation':('Python','runtime','프로그램 실행')}
    return AdvisoryDraft(completion=[SuggestedCompletion(feature_id=token.split(':')[1],criteria=['담당자가 생성하면 기록이 저장된다.']) for token in missing if token.startswith('done:')],
        technology=[SuggestedTechnology(choice=choices[role][0],area=choices[role][1],reason=choices[role][2])
                    for role in missing_technology_areas(document)],
        project_type=None,flow=None,exceptions=[])


class RequiredEightTests(unittest.TestCase):
    def setUp(self):
        self.template=Template(TEMPLATE);self.state=ready_state(self.template)
        self.calls=[]
        def suggest(payload):
            self.calls.append('suggest');return draft_for(self.state,payload['requirements'])
        def review(payload):
            self.calls.append('review');return CompletionReview(conflicts=[])
        self.processor=SimpleNamespace(template=self.template,suggest=suggest,review_completion=review)

    def doc(self,s=None):return self.template.export(s if s is not None else self.state)
    def propose(self,s=None):
        r=TurnResult(state=(s if s is not None else self.state).model_copy(deep=True))
        create_proposal(self.processor,r,RecoveryBudget());self.assertFalse(r.reviews,r.reviews);return r.state
    def approve(self,s,cmd):
        r=apply_decision(self.processor,s,cmd);self.assertFalse(r.reviews,r.reviews)
        record_source_review(self.template,s,r);return r.state

    def test_platform_only_missing_is_question_not_proposal(self):
        self.state.cells.pop(P);d=self.doc();c=missing_candidates(d,self.state)
        self.assertEqual([x['token'] for x in c],['platform'])
        a=essential_fallback_questions(d,c,self.state)
        self.assertEqual(register_questions(self.state,d,c,a),['platform'])
        self.assertEqual(self.state.questions[0].target,Target(path=P));validate_state(self.template,self.state)
        self.assertFalse(proposal_ready(d,self.state))
        self.assertEqual(register_questions(self.state,d,c,a),[])

    def test_platform_formats_and_no_app_inference(self):
        for platforms in (['PC 브라우저'],['모바일 브라우저'],['Android 앱'],['웹','iOS 앱']):
            self.state.cells[P].value=platforms
            self.assertTrue(requirement_sufficient(self.doc(),'platform'))
            self.assertNotIn('platform',[c['token'] for c in missing_candidates(self.doc(),self.state)])
        for platforms in ([],[' ']):
            self.state.cells[P].value=platforms
            self.assertFalse(requirement_sufficient(self.doc(),'platform'))

    def test_platform_question_cannot_be_demoted(self):
        self.state.cells.pop(P);d=self.doc();c=missing_candidates(d,self.state)
        register_questions(self.state,d,c,essential_fallback_questions(d,c,self.state));q=self.state.questions[0]
        self.assertEqual(validate_queue_tiers([QueueTier(question_id=q.id,tier='P1',reason='선택')],self.state),['blocking_question_cannot_be_deferred:'+q.id])

    def test_platform_answer_closes_correct_target(self):
        self.state.cells.pop(P);d=self.doc();c=missing_candidates(d,self.state)
        register_questions(self.state,d,c,essential_fallback_questions(d,c,self.state));before=self.state.model_copy(deep=True)
        self.state.cells[P]=Cell(value=['모바일 브라우저'],evidence=[])
        resolve_satisfied_questions(self.state,self.doc(),before,d,'모바일 브라우저')
        self.assertFalse(self.state.questions);self.assertIn('platform',self.state.resolved_required)
        self.assertEqual(self.doc()['release_scope']['supported_platforms'],['모바일 브라우저'])

    def test_required_defer_does_not_enable_handoff(self):
        self.state.cells.pop(P);self.state.deferred_required=['platform']
        self.assertFalse(proposal_ready(self.doc(),self.state));self.assertFalse(planning_ready(self.doc(),self.state))

    def test_optional_deferred_not_blocking_but_explicit_decision_blocks(self):
        q=Question(id='Q0001',kind='missing',target=Target(path='data_rules.storage_and_management'),text='보관 기간은?')
        self.state.deferred_questions=[q]
        self.assertTrue(proposal_ready(self.doc(),self.state))
        record_required(self.state,q,'deferred','/defer')
        self.assertFalse(proposal_ready(self.doc(),self.state))

    def test_missing_approval_requirements_excluded_feature_ignored(self):
        self.assertEqual(missing_required_proposals(self.doc()),['technology','done:FEAT-001'])
        self.assertTrue(proposal_ready(self.doc(),self.state));self.assertFalse(planning_ready(self.doc(),self.state))
        self.assertIsNone(handoff_status(self.template,self.state)['requirements'])

    def test_generation_requires_tech_and_completion(self):
        d=self.doc();draft=draft_for(self.state,d);draft.technology=[]
        self.assertIn('technology_missing_required_proposal',check_draft(draft,d,self.state,self.template,require_missing_technology=True))
        draft=draft_for(self.state,d);draft.completion=[]
        self.assertIn('completion_missing_included_feature',check_draft(draft,d,self.state,self.template,require_missing_technology=True))

    def test_unapproved_candidate_not_exported_no_duplicate(self):
        d=self.doc();s=self.propose();self.assertEqual(self.calls,['suggest','review']);self.assertEqual(self.doc(s),d)
        self.assertFalse(planning_ready(self.doc(s),s));self.assertIsNotNone(pending_batch(s))
        self.assertFalse(invalidate_stale(self.template,s));self.propose(s);self.assertEqual(len(self.calls),2)

    def test_full_approval_and_handoff(self):
        s=self.approve(self.propose(),'/approve P0001');d=self.doc(s)
        self.assertEqual(missing_required_proposals(d),[]);self.assertTrue(planning_ready(d,s))
        self.assertEqual(handoff_status(self.template,s)['status'],'ready')
        self.assertEqual({entry['choice'] for entry in d['release_scope']['tech_stack']},{'SQLite','React'})
        self.assertEqual(d['release_scope']['features'][1]['done_criteria'],[])

    def test_partial_approval_then_new_missing_only_proposal(self):
        s=self.approve(self.propose(),'/approve P0001 C1');d=self.doc(s)
        self.assertEqual(missing_required_proposals(d),['technology']);self.assertFalse(planning_ready(d,s))
        s=self.propose(s);self.assertEqual(pending_batch(s).id,'P0001');self.assertEqual(pending_batch(s).selected,['C1'])
        s=self.approve(s,'/approve P0001 T1,T2');self.assertTrue(planning_ready(self.doc(s),s))

    def test_rejection_preserves_requirements_and_gate(self):
        s=self.approve(self.propose(),'/reject P0001');self.assertEqual(self.doc(s),self.doc())
        self.assertFalse(planning_ready(self.doc(s),s));self.assertIsNone(pending_batch(s))
        self.propose(s);self.assertEqual(len(self.calls),2)

    def test_existing_approved_values_preserved_and_no_duplicate_proposal(self):
        s=self.approve(self.propose(),'/approve P0001');d=self.doc(s)
        self.assertEqual(missing_required_proposals(d),[])
        self.assertFalse(draft_for(s,d).completion);self.assertFalse(draft_for(s,d).technology)
        self.assertIn('completion_invalid_or_existing_target',check_draft(draft_for(self.state,self.doc()),d,s,self.template))
        self.assertIn('technology_invalid_or_duplicate',check_draft(draft_for(self.state,self.doc()),d,s,self.template))

    def test_persistence_and_removal_reopens_gate(self):
        s=self.approve(self.propose(),'/approve P0001');s=ProjectState.model_validate_json(s.model_dump_json());validate_state(self.template,s)
        self.assertTrue(planning_ready(self.doc(s),s));s.cells.pop(F+'done_criteria@R0001')
        self.assertEqual(missing_required_proposals(self.doc(s)),['done:FEAT-001']);self.assertFalse(planning_ready(self.doc(s),s))

    def test_newly_included_feature_requires_criteria(self):
        s=self.approve(self.propose(),'/approve P0001');s.cells[F+'included_in_release@R0002'].value=True
        s.cells[F+'behavior_and_value@R0002']=Cell(value='담당자가 기록을 내보낸다.',evidence=[])
        self.assertEqual(missing_required_proposals(self.doc(s)),['done:FEAT-002']);self.assertTrue(proposal_ready(self.doc(s),s))
        self.assertFalse(planning_ready(self.doc(s),s))

    def test_failed_source_blocks_proposal(self):
        self.state.source_review_status='failed';self.state.source_review_issues=['원문 검증 실패']
        s=self.propose();self.assertFalse(self.calls);self.assertIsNone(pending_batch(s))

    def test_blank_completion_can_be_filled_without_overwriting_confirmed_values(self):
        self.state.cells[F+'done_criteria@R0001']=Cell(value=[' '],evidence=[])
        self.assertIn('done:FEAT-001',missing_required_proposals(self.doc()))
        s=self.approve(self.propose(),'/approve P0001')
        self.assertTrue(planning_ready(self.doc(s),s))
        self.assertEqual(self.doc(s)['release_scope']['features'][0]['done_criteria'],['담당자가 생성하면 기록이 저장된다.'])

    def test_explicit_mandatory_defer_is_not_ready(self):
        self.state.deferred_required=['platform'];self.state.cells.pop(P)
        self.assertIn('missing_mandatory_requirements',termination_readiness(self.state,self.doc())['blockers'])

    def test_resume_legacy_platform_token(self):
        from updates.answer_flow import resume_required
        self.state.cells.pop(P);self.state.deferred_required=['platform']
        result=resume_required(self.processor,self.state,'/resume platform')
        self.assertFalse(result.reviews,result.reviews)
        self.assertEqual(question_key(result.state.questions[0]),'platform')
        self.assertEqual(result.state.questions[0].target,Target(path=P))
        self.assertNotIn('platform',result.state.deferred_required)

    def test_question_termination_separate_from_final_handoff(self):
        a=termination_readiness(self.state,self.doc());self.assertTrue(a['ready']);self.assertEqual(a['missing_required_proposals'],['technology','done:FEAT-001'])
        self.assertFalse(planning_ready(self.doc(),self.state))

    def test_b_policy_persists_failed_draft_but_withholds_handoff(self):
        import tempfile, json
        from main import Project
        state = self.approve(self.propose(), '/approve P0001')
        self.assertEqual(handoff_status(self.template,state)['status'],'ready')
        before = state.model_copy(deep=True)
        state.cells['overview.summary'].value = '수정된 미검증 요구사항'
        result = TurnResult(state=state,saved=1,review_blocked=True,reviews=['원문 검토 실패'])
        record_source_review(self.template,before,result)
        with tempfile.TemporaryDirectory() as root:
            project = Project(Path(root),'B_POLICY',self.template,self.processor)
            project._commit(state)
            self.assertEqual(json.loads(project.output_path.read_text(encoding='utf8')),self.doc(state))
            report = json.loads(project.command('/handoff'))
            self.assertEqual(report['status'],'verification_failed')
            self.assertIsNone(report['requirements'])
            restored = project.read()
            fixed = TurnResult(state=restored.model_copy(deep=True),source_review_verified=True,reviewed_project=True)
            record_source_review(self.template,restored,fixed)
            project._commit(fixed.state)
            report = json.loads(project.command('/handoff'))
            self.assertEqual(report['status'],'ready')
            self.assertEqual(report['requirements'],self.doc(fixed.state))

    def test_b_policy_stale_missing_or_old_verification_withholds_handoff(self):
        state = self.approve(self.propose(), '/approve P0001')
        for mode in ('changed','unreviewed','old_version'):
            with self.subTest(mode=mode):
                s=state.model_copy(deep=True)
                if mode=='changed': s.cells['overview.summary'].value='변경됨'
                elif mode=='unreviewed': s.source_review_status='unreviewed';s.source_review_digest=None
                else: s.source_review_version='old'
                self.assertTrue(planning_ready(self.doc(s),s))
                status=handoff_status(self.template,s)
                self.assertEqual(status['status'],'semantic_review_required')
                self.assertIsNone(status['requirements'])

    def test_blocked_source_review_without_details_is_fail_closed(self):
        state=self.approve(self.propose(),'/approve P0001')
        result=TurnResult(state=state.model_copy(deep=True),review_blocked=True,source_review_verified=True)
        record_source_review(self.template,state,result)
        self.assertEqual(handoff_status(self.template,result.state)['status'],'verification_failed')
        self.assertIsNone(handoff_status(self.template,result.state)['requirements'])

if __name__=='__main__':unittest.main()
