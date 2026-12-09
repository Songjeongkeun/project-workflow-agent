"""Required-or-requested proposal policy; offline, no live model calls."""
from __future__ import annotations

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from core.action_routing import command_for, plan_actions
from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, TurnResult
from core.planning_schema import (AdvisoryBatch, AdvisoryDraft, Cell, CompletionReview, ProjectState,
    ProposalRevision, REVIEW_VERSION, Row, SuggestedCompletion, SuggestedException, SuggestedPatch,
    SuggestedTechnology, Target, Template, ensure_public_ids, validate_state, validate_transition)
from core.technology_policy import (missing_technology_areas, required_technology_areas, technology_roles)
from proposals.proposal_flow import (apply_decision, create_proposal, digest, handoff_status, pending_batch,
    planning_ready, record_source_review, revise_proposal)
from proposals.proposal_policy import (POLICY_VERSION, behavior_detail_gap, completion_sufficient,
    explicit_recommendation, recommendation_scope, restrict_draft)
from questions.required_check import missing_required_proposals, missing_candidates
from tests.test_required8_regression import TEMPLATE, F, ready_state


def tech(choice,area=None):
    return SuggestedTechnology(choice=choice,area=area,reason='해당 기술 영역 구현')


def draft(completion=(), technology=(), exceptions=(), patches=(), **kwargs):
    return AdvisoryDraft(completion=list(completion),technology=list(technology),exceptions=list(exceptions),
                         patches=list(patches),project_type=kwargs.get('project_type'),flow=kwargs.get('flow'))


def feature(fid,name,behavior,done=(),included=True):
    return {'id':fid,'name':name,'behavior_and_value':behavior,'done_criteria':list(done),
            'included_in_release':included}


def document(project=None,platforms=(),features=(),stack=(),components=None):
    return {'release_scope':{'project_type':project,'supported_platforms':list(platforms),'features':list(features),
                             'tech_stack':[t.model_dump() for t in stack], 'service_components_and_integrations':components}}


def add_stack(state,*entries):
    for entry in entries:
        rid=f'R{state.next_row:04d}'
        while rid in state.rows:
            state.next_row+=1;rid=f'R{state.next_row:04d}'
        state.next_row+=1
        state.rows[rid]=Row(path='release_scope.tech_stack',label=entry.choice)
        for key in ('choice','area','reason'):
            value=getattr(entry,key)
            if value is not None:
                state.cells[f'release_scope.tech_stack.{key}@{rid}']=Cell(value=value,evidence=[])


class TechnologyPolicyTests(unittest.TestCase):
    def test_conditional_roles_different_projects(self):
        cases=[
            (document('정적 웹사이트',['웹'],[feature('FEAT-001','소개','소개 문구를 표시한다.')]),{'frontend'}),
            (document('업무용 웹서비스',['PC 브라우저'],[feature('FEAT-001','기록 관리','관리자가 신청 기록을 저장한다.')]),{'frontend','backend','database'}),
            (document('HTTP API 서비스 전용',['HTTP API'],[feature('FEAT-001','계산','계산 결과를 API로 반환한다.')]),{'backend'}),
            (document('로컬 전용 CLI 프로그램',['CLI'],[feature('FEAT-001','변환','입력 파일을 변환한다.')]),{'runtime'}),
            (document('AI 에이전트',['CLI'],[feature('FEAT-001','문서 분석','LLM을 사용해 분석한다.')]),{'runtime','ai_ml'}),
            (document('데이터 분석 프로그램',['PC'],[feature('FEAT-001','분석','데이터를 분석한다.')]),{'runtime','data_processing'}),
            (document('게임',['PC'],[feature('FEAT-001','이동','캐릭터를 조작한다.')]),{'game_engine'}),
            (document('로봇 제어',['로봇'],[feature('FEAT-001','이동','로봇을 이동시킨다.')]),{'robotics'}),
            (document('임베디드 시스템',['장치'],[feature('FEAT-001','센서','센서값을 읽는다.')]),{'embedded'}),
        ]
        for doc,roles in cases:
            with self.subTest(roles=roles):
                self.assertEqual(set(required_technology_areas(doc)),roles)

    def test_omitted_categories_only(self):
        feats=[feature('FEAT-001','로그인','회원이 로그인한다.'),feature('FEAT-002','기록','관리자가 기록을 저장한다.')]
        stack=[tech('React','프론트엔드')]
        d=document('업무용 웹서비스',['PC 브라우저'],feats,stack)
        self.assertEqual(set(missing_technology_areas(d)),{'backend','database','authentication'})
        d['release_scope']['tech_stack'] += [tech('FastAPI','백엔드').model_dump(),tech('PostgreSQL','DB').model_dump(),tech('서버 관리 세션','인증').model_dump()]
        self.assertEqual(missing_technology_areas(d),[])

    def test_static_local_excluded_and_negative(self):
        d=document('정적 웹사이트',['웹'],[
            feature('FEAT-001','정적 소개','소개를 표시한다. 로그인 기능은 제공하지 않는다.'),
            feature('FEAT-002','로그인과 DB','회원이 로그인하고 데이터를 저장한다.',included=False)],
            [tech('HTML','frontend')],components='서버는 사용하지 않는다. DB는 도입하지 않는다.')
        self.assertEqual(required_technology_areas(d),['frontend'])
        self.assertEqual(missing_technology_areas(d),[])

    def test_local_browser_persistence_needs_no_server(self):
        d=document('로컬 전용 웹앱',['웹'],[feature('FEAT-001','메모','사용자가 메모를 저장한다.')],
                   [tech('React','frontend'),tech('IndexedDB','DB')])
        self.assertEqual(set(required_technology_areas(d)),{'frontend','database'})
        self.assertEqual(missing_technology_areas(d),[])

    def test_explicit_no_server_and_api_only_are_respected(self):
        local=document('웹서비스',['PC 브라우저'],[feature('FEAT-001','메모','사용자가 메모를 저장한다.')],
                       [tech('React','frontend'),tech('IndexedDB','DB')],components='서버는 사용하지 않는다.')
        self.assertEqual(missing_technology_areas(local),[])
        api=document('API 서버',['웹 API'],stack=[tech('FastAPI','backend')])
        self.assertEqual(required_technology_areas(api),['backend'])

    def test_auxiliary_tools_do_not_fill_core_roles_by_mislabeling(self):
        for choice,area,not_role in [('Playwright','frontend','frontend'),('Docker','backend','backend'),
                                    ('Alembic','DB','database'),('SQLAlchemy','DB','database'),
                                    ('Tailwind CSS','frontend','frontend'),('React','backend','backend')]:
            with self.subTest(choice=choice):
                self.assertNotIn(not_role,technology_roles(tech(choice,area)))
        d=document('CLI 프로그램',['CLI'],stack=[tech('Docker','deployment')])
        self.assertEqual(missing_technology_areas(d),['runtime'])

    def test_integrated_technology_and_explicit_required_auxiliary(self):
        self.assertEqual(technology_roles(tech('Next.js','풀스택')),{'frontend','backend'})
        self.assertEqual(technology_roles(tech('Redis','DB')),{'database'})
        d=document('업무용 웹서비스',['웹'],stack=[tech('Next.js','풀스택')],components='ORM 도구를 반드시 사용한다.')
        self.assertEqual(missing_technology_areas(d),['orm'])
        # A testing requirement alone is not a requirement for a test framework.
        d['release_scope']['service_components_and_integrations']='프론트엔드 테스트를 반드시 수행한다.'
        self.assertNotIn('testing',required_technology_areas(d))

    def test_placeholder_and_architecture_label_not_concrete_stack(self):
        for choice,area in [('TBD','frontend'),('REST API','backend'),('프론트엔드','frontend'),('기술 스택','backend'),('','DB')]:
            with self.subTest(choice=choice):
                self.assertEqual(technology_roles(tech(choice,area)),set())

    def test_external_integration_required_only_when_applicable(self):
        d=document('CLI 프로그램',['CLI'],[feature('FEAT-001','동기화','외부 API를 호출한다.')],[tech('Python','runtime')])
        self.assertIn('integration',missing_technology_areas(d))
        d['release_scope']['features'][0]['included_in_release']=False
        self.assertNotIn('integration',required_technology_areas(d))

    def test_external_integration_negation_is_local_to_the_action(self):
        cases = [
            ('사내 OIDC 제공자와 연동한다. 그 외 외부 서비스 연동은 없다.', False),
            ('외부 서비스와 연동하지 않는다.', False),
            ('결제 API를 호출하지 않는다.', False),
            ('외부 날씨 API와 연동하지 않는다. 외부 재고 API와 연동한다.', True),
            ('외부 서비스와 연동하지 않고 외부 재고 API와 연동한다.', True),
            ('외부 재고 API와 연동한다. 결제 API 호출은 없다.', True),
            ('외부 API를 호출하지 않으면 동기화에 실패한다.', True),
        ]
        for components, required in cases:
            with self.subTest(components=components):
                d = document('CLI 프로그램', ['CLI'], stack=[tech('Python', 'runtime')], components=components)
                self.assertEqual('integration' in missing_technology_areas(d), required)


class ProposalPolicyTests(unittest.TestCase):
    def setUp(self):
        self.template=Template(TEMPLATE)
        self.state=ready_state(self.template)
        self.calls=[]

    def mark_verified(self,state):
        ensure_public_ids(state);validate_state(self.template,state)
        state.source_review_status='verified';state.source_review_digest=digest(self.template.export(state));state.source_review_version=REVIEW_VERSION
        return state

    def complete(self):
        state=self.state.model_copy(deep=True)
        add_stack(state,tech('React','frontend'),tech('SQLite','DB'))
        state.cells[F+'done_criteria@R0001']=Cell(value=['담당자가 기록을 생성하면 기록이 저장된다.'],evidence=[])
        return self.mark_verified(state)

    def processor(self,candidate):
        def suggest(payload):
            self.calls.append(('suggest',copy.deepcopy(payload['proposal_policy'])))
            return candidate.model_copy(deep=True)
        def review(payload):
            self.calls.append(('review',copy.deepcopy(payload.get('proposal_policy'))))
            return CompletionReview(conflicts=[],reviewed_patch_ids=payload['reviewed_patch_ids_expected'])
        return SimpleNamespace(template=self.template,suggest=suggest,review_completion=review)

    def generate(self,state,candidate,request=None,force=True):
        processor=self.processor(candidate);result=TurnResult(state=state.model_copy(deep=True))
        create_proposal(processor,result,RecoveryBudget(),force=force,recommendation_request=request)
        return processor,result

    def approve(self,processor,state,command):
        result=apply_decision(processor,state,command)
        self.assertFalse(result.reviews,result.reviews)
        record_source_review(self.template,state,result)
        validate_transition(self.template,state,result.state,command)
        return result.state

    def test_confirmed_internal_auth_without_external_integration_is_ready(self):
        state = self.complete()
        add_stack(state, tech('FastAPI', 'backend'), tech('OpenID Connect (OIDC)', 'authentication'))
        path = 'release_scope.service_components_and_integrations'
        internal = '사내 계정으로 로그인한다. 사내 OIDC 제공자와 연동한다.'
        state.cells[path] = Cell(value=internal + ' 그 외 외부 서비스 연동은 없다.', evidence=[])
        self.mark_verified(state)
        self.assertEqual(handoff_status(self.template, state)['status'], 'ready')
        _, result = self.generate(state, draft(), force=False)
        self.assertIsNone(pending_batch(result.state))
        self.assertEqual(self.calls, [])

        state.cells[path] = Cell(value=internal + ' 외부 재고 API와 연동한다.', evidence=[])
        self.mark_verified(state)
        handoff = handoff_status(self.template, state)
        self.assertNotEqual(handoff['status'], 'ready')
        self.assertEqual(handoff['missing_technology_areas'], ['integration'])

    def test_all_complete_skips_api_both_auto_and_manual(self):
        state=self.complete()
        processor=SimpleNamespace(template=self.template,suggest=Mock(side_effect=AssertionError('must not call')),
                                  review_completion=Mock(side_effect=AssertionError('must not call')))
        for force in (False,True):
            with self.subTest(force=force):
                result=TurnResult(state=state.model_copy(deep=True))
                create_proposal(processor,result,RecoveryBudget(),force=force)
                self.assertEqual(result.state.proposal_generation_status,'empty')
                self.assertIsNone(pending_batch(result.state))
                self.assertEqual(handoff_status(self.template,result.state)['status'],'ready')
        processor.suggest.assert_not_called();processor.review_completion.assert_not_called()

    def test_thirteen_features_complete_tech_drops_four_optional_tools(self):
        state=self.complete();state.cells.pop(F+'done_criteria@R0001')
        for i in range(3,15):
            rid=f'R{i+100:04d}';name=f'기록 처리 {i}'
            state.rows[rid]=Row(path='release_scope.features',label=name)
            for field,value in [('name',name),('behavior_and_value',f'담당자가 기록 {i}을 처리한다.'),('included_in_release',True)]:
                state.cells[F+field+'@'+rid]=Cell(value=value,evidence=[])
        self.mark_verified(state)
        before=self.template.export(state)
        c=[SuggestedCompletion(feature_id=f['id'],criteria=['정해진 처리 결과가 저장된다.']) for f in before['release_scope']['features'] if f['included_in_release']]
        extra=[tech('Celery Beat','async_jobs'),tech('Alembic','migration'),tech('pytest','testing'),tech('Playwright','testing')]
        candidate=draft(c,extra,project_type='기타 유형',flow='추가 흐름')
        processor,result=self.generate(state,candidate,force=False)
        self.assertFalse(result.reviews,result.reviews)
        b=pending_batch(result.state);self.assertIsNotNone(b)
        self.assertEqual(len(b.draft.completion),13);self.assertFalse(b.draft.technology)
        self.assertIsNone(b.draft.project_type);self.assertIsNone(b.draft.flow)
        self.assertEqual(before,self.template.export(result.state));self.assertIsNone(handoff_status(self.template,result.state)['requirements'])
        self.assertEqual(self.calls[0][1]['missing_technology_areas'],[])
        self.assertEqual(self.calls[0][1]['optional_kinds'],[])
        approved=self.approve(processor,result.state,'/approve P0001')
        self.assertEqual(handoff_status(self.template,approved)['status'],'ready')
        self.assertEqual(approved.source_review_status,'verified')

    def test_partial_technology_approval_blocks_until_last_role(self):
        state=self.state.model_copy(deep=True)
        state.cells[F+'done_criteria@R0001']=Cell(value=['기록 생성 후 저장 결과를 확인한다.'],evidence=[])
        self.mark_verified(state)
        processor,result=self.generate(state,draft(technology=[tech('SQLite','DB'),tech('React','frontend'),tech('Alembic','migration')]))
        self.assertFalse(result.reviews,result.reviews)
        self.assertEqual([t.choice for t in pending_batch(result.state).draft.technology],['SQLite','React'])
        s=self.approve(processor,result.state,'/approve P0001 T1')
        self.assertEqual(handoff_status(self.template,s)['missing_technology_areas'],['frontend'])
        self.assertIsNone(handoff_status(self.template,s)['requirements'])
        processor,r=self.generate(s,draft(technology=[tech('React','frontend'),tech('Docker','deployment')]))
        self.assertFalse(r.reviews,r.reviews)
        self.assertEqual([t.choice for t in pending_batch(r.state).draft.technology],['SQLite','React'])
        self.assertEqual(pending_batch(r.state).selected,['T1'])
        s=self.approve(processor,r.state,'/approve P0001 T2')
        self.assertEqual(handoff_status(self.template,s)['status'],'ready')
        self.assertEqual({t['choice'] for t in self.template.export(s)['release_scope']['tech_stack']},{'SQLite','React'})

    def test_optional_cannot_satisfy_missing_role_even_with_fake_area(self):
        state=self.state.model_copy(deep=True);add_stack(state,tech('SQLite','DB'))
        state.cells[F+'done_criteria@R0001']=Cell(value=['저장 결과를 확인한다.'],evidence=[]);self.mark_verified(state)
        _,r=self.generate(state,draft(technology=[tech('Playwright','frontend')]))
        self.assertTrue(r.reviews);self.assertIsNone(pending_batch(r.state))
        self.assertIn('technology_area_missing:frontend',r.state.proposal_error_codes)
        self.assertEqual(self.template.export(r.state),self.template.export(state))
        self.assertEqual(handoff_status(self.template,r.state)['status'],'user_confirmation_required')
        self.assertEqual(len([x for x in self.calls if x[0]=='suggest']),2)
        self.assertFalse([x for x in self.calls if x[0]=='review'])

    def test_explicit_recommendation_optional_and_narrow_no_block(self):
        state=self.complete()
        _,r=self.generate(state,draft(technology=[tech('Tailwind CSS','styling'),tech('pytest','testing'),tech('FastAPI','backend')],flow='새 흐름'),
                          request='디자인 라이브러리 추천해줘')
        self.assertFalse(r.reviews,r.reviews);batch=pending_batch(r.state)
        self.assertEqual([t.choice for t in batch.draft.technology],['Tailwind CSS'])
        self.assertIsNone(batch.draft.flow);self.assertEqual(batch.recommendation_request,'디자인 라이브러리 추천해줘')
        self.assertEqual(batch.proposal_policy_version,POLICY_VERSION)
        self.assertEqual(handoff_status(self.template,r.state)['status'],'ready')
        self.assertEqual(self.template.export(r.state),self.template.export(state))
        restored=ProjectState.model_validate_json(r.state.model_dump_json());validate_state(self.template,restored)
        self.assertEqual(pending_batch(restored).recommendation_request,batch.recommendation_request)

    def test_explicit_tech_scope_does_not_allow_unrequested_exceptions(self):
        state=self.complete()
        e=SuggestedException(condition='파일 없음',system_response='메시지 표시',user_guidance=None,recovery=None,related_features=['FEAT-001'])
        _,r=self.generate(state,draft(technology=[tech('pytest','testing')],exceptions=[e]),request='테스트 도구 추천해줘')
        self.assertFalse(r.reviews,r.reviews)
        self.assertEqual([t.choice for t in pending_batch(r.state).draft.technology],['pytest']);self.assertFalse(pending_batch(r.state).draft.exceptions)
        self.assertEqual(handoff_status(self.template,r.state)['status'],'ready')

    def test_request_route_keeps_exact_scope_and_not_source(self):
        raw='디자인 라이브러리 추천해줘'
        self.assertEqual(command_for(raw),'/propose')
        self.assertEqual(plan_actions(raw),[{'text':raw,'command':'/propose'}])
        self.assertEqual(plan_actions(raw,source_name='input.txt'),[{'text':raw,'command':None}])
        self.assertIsNone(explicit_recommendation('/propose'))
        self.assertIsNone(explicit_recommendation('기술 스택을 변경해줘'))
        self.assertIsNone(explicit_recommendation('추천 기능을 추가해줘'))
        self.assertIsNone(command_for('회원에게 상품을 추천하는 기능을 만들어줘'))
        self.assertEqual(recommendation_scope('프론트엔드와 ORM 추천해줘',self.template.export(self.complete())).technology_areas,{'frontend','orm'})
        self.assertFalse(recommendation_scope('FEAT-999 예외 추천해줘',self.template.export(self.complete())).kinds)

    def test_scope_guard_on_approval_and_revision(self):
        processor,r=self.generate(self.complete(),draft(technology=[tech('Tailwind CSS','styling')]),request='디자인 라이브러리 추천해줘')
        self.assertFalse(r.reviews,r.reviews)
        original=r.state;new_draft=pending_batch(original).draft.model_copy(deep=True)
        new_draft.technology=[tech('pytest','testing')]
        revision=ProposalRevision(batch_id='P0001',item_ids=['T1'],draft=new_draft,reason='테스트로 바꿈',quotes=['T1 수정'])
        rev=revise_proposal(processor,original,revision,Source('T1 수정'),0,len('T1 수정'))
        self.assertTrue(rev.reviews);self.assertEqual(len(rev.state.advisory_batches),1)
        tampered=original.model_copy(deep=True);pending_batch(tampered).draft=new_draft
        approved=apply_decision(processor,tampered,'/approve P0001')
        self.assertTrue(approved.reviews);self.assertEqual(self.template.export(approved.state),self.template.export(original))

    def test_vague_completion_is_supplemented_without_erasing_old(self):
        s=self.complete();s.cells[F+'done_criteria@R0001'].value=['정상 작동'];self.mark_verified(s)
        self.assertIn('done:FEAT-001',missing_required_proposals(self.template.export(s)))
        processor,r=self.generate(s,draft(completion=[SuggestedCompletion(feature_id='FEAT-001',criteria=['담당자가 생성하면 기록이 저장된다.'])]))
        self.assertFalse(r.reviews,r.reviews);self.assertIsNone(handoff_status(self.template,r.state)['requirements'])
        s=self.approve(processor,r.state,'/approve P0001 C1')
        self.assertEqual(self.template.export(s)['release_scope']['features'][0]['done_criteria'],['정상 작동','담당자가 생성하면 기록이 저장된다.'])
        self.assertEqual(handoff_status(self.template,s)['status'],'ready')

    def test_vague_model_completion_cannot_approve(self):
        s=self.complete();s.cells.pop(F+'done_criteria@R0001');self.mark_verified(s)
        _,r=self.generate(s,draft(completion=[SuggestedCompletion(feature_id='FEAT-001',criteria=['정상 작동'])]))
        self.assertTrue(r.reviews);self.assertIsNone(pending_batch(r.state));self.assertIn('completion_empty_or_duplicate',r.state.proposal_error_codes)

    def test_safe_required_behavior_gap_and_approval_preserves_known_text(self):
        s=self.complete();old='담당자가 기록을 생성한다.\n구현 방식은 미정이다.'
        s.cells[F+'behavior_and_value@R0001'].value=old;self.mark_verified(s)
        self.assertIn('detail:FEAT-001',missing_required_proposals(self.template.export(s)))
        target=Target(path=F+'behavior_and_value',item='R0001')
        proposed='담당자가 기록을 생성한다.\n입력 양식을 제출하면 저장 결과를 표시한다.'
        patch=SuggestedPatch(target=target,previous_value=old,value=proposed,reason='미정 구현 방식 보완',related_features=['FEAT-001'])
        optional=SuggestedPatch(target=Target(path='user_experience.flow'),previous_value=None,value='새 흐름',reason='선택 사항',related_features=['FEAT-001'])
        processor,r=self.generate(s,draft(patches=[patch,optional]))
        self.assertFalse(r.reviews,r.reviews);self.assertEqual(len(pending_batch(r.state).draft.patches),1)
        self.assertIsNone(handoff_status(self.template,r.state)['requirements'])
        s=self.approve(processor,r.state,'/approve P0001 S1')
        self.assertEqual(self.template.export(s)['release_scope']['features'][0]['behavior_and_value'],proposed)
        self.assertEqual(handoff_status(self.template,s)['status'],'ready')

    def test_unsafe_behavior_change_cannot_fill_required_gap(self):
        s=self.complete();old='담당자만 기록을 생성한다.\n구현 방식은 미정이다.'
        s.cells[F+'behavior_and_value@R0001'].value=old;self.mark_verified(s)
        patch=SuggestedPatch(target=Target(path=F+'behavior_and_value',item='R0001'),previous_value=old,value='모든 사용자가 기록을 생성한다.',reason='잘못된 변경',related_features=['FEAT-001'])
        _,r=self.generate(s,draft(patches=[patch]))
        self.assertTrue(r.reviews);self.assertIn('required_feature_detail_missing:FEAT-001',r.state.proposal_error_codes)
        self.assertEqual(self.template.export(r.state),self.template.export(s))

    def test_missing_behavior_stays_question_not_ai(self):
        s=self.complete();s.cells[F+'behavior_and_value@R0001'].value='구현 방식은 미정이다.';self.mark_verified(s)
        self.assertIn('behavior:FEAT-001',[x['token'] for x in missing_candidates(self.template.export(s),s)])
        _,r=self.generate(s,draft());self.assertFalse(self.calls);self.assertIsNone(pending_batch(r.state))
        self.assertFalse(behavior_detail_gap('담당자가 기록을 생성한다.\n승인 권한은 미정이다.'))

    def test_unverified_optional_patch_does_not_poison_valid_completion(self):
        s=self.complete();s.cells.pop(F+'done_criteria@R0001');self.mark_verified(s)
        bad=SuggestedPatch(target=Target(path='data_rules.fields.purpose',item='UNKNOWN'),previous_value=None,value='임의 정보',reason='불필요',related_features=['FEAT-001'])
        _,r=self.generate(s,draft(completion=[SuggestedCompletion(feature_id='FEAT-001',criteria=['기록 생성 결과가 저장된다.'])],patches=[bad]))
        self.assertFalse(r.reviews,r.reviews);self.assertFalse(pending_batch(r.state).draft.patches)

    def test_explicit_optional_approval_does_not_modify_existing_stack(self):
        processor,r=self.generate(self.complete(),draft(technology=[tech('pytest','testing')]),request='테스트 도구 추천해줘')
        s=self.approve(processor,r.state,'/approve P0001 T1')
        self.assertEqual({t['choice'] for t in self.template.export(s)['release_scope']['tech_stack']},{'React','SQLite','pytest'})
        self.assertEqual(handoff_status(self.template,s)['status'],'ready')

    def test_legacy_batch_without_policy_metadata_loads(self):
        batch=AdvisoryBatch(id='P0001',base_digest='0'*64,draft=draft(technology=[tech('pytest','testing')]))
        data=batch.model_dump();data.pop('proposal_policy_version');data.pop('recommendation_request')
        restored=AdvisoryBatch.model_validate(data)
        self.assertIsNone(restored.proposal_policy_version);self.assertIsNone(restored.recommendation_request)
