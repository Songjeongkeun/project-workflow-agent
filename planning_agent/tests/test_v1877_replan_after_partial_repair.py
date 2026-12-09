"""A rejected duplicate write can become a separately reviewed no-op plan."""
from hashlib import sha256
from unittest.mock import patch
import pytest
from core.model_runtime import GPT_USAGE_BUDGET_EXHAUSTED, ModelError, RecoveryBudget
from core.planning_schema import Cell,TurnPlan,TurnOperation,TurnReview,TurnRepair,PendingInput
from updates.answer_flow import process_turn
from tests.test_v1867_regression import ready_project
from tests.test_v1875_compound_and_deferred_technology import DEFER,GENERATE
from proposals.proposal_flow import digest

TEXT='인증·인가 구현 방식은 개발 단계에서 결정할 미정 사항으로 유지하고 기존 권한 정책은 그대로 반영해 줘.'


def configure(p,*,bad_review=False):
 s=p.read();s.questions=[];s.deferred_questions=[]
 s.cells['policies.open_considerations']=Cell(value=[DEFER],evidence=[])
 s.source_review_digest=digest(p.template.export(s));p._commit(s)
 plans=[];reviews=[];repairs=[]
 def plan(payload):
  plans.append(payload)
  if len(plans)==1:return TurnPlan(intent='information',operations=[])
  return TurnPlan(intent='requirements',operations=[TurnOperation(action='extend',path='policies.open_considerations',value=['구체적인 인증 방식은 개발 단계에서 결정하므로 미정으로 유지한다.'],quotes=[TEXT])] if len(plans)==2 else [])
 def review(payload):
  reviews.append(payload)
  invalid=bool(payload['plan']['operations']) or bad_review
  return TurnReview(valid=not invalid,issues=['policies.open_considerations: 기존 값과 의미가 중복이다. 추가 작업 없이 유지해야 한다.'] if invalid else [],reviewed_targets=payload['required_review_targets'])
 def repair(payload):
  repairs.append(payload);return TurnRepair(explanation='부분 교정에는 작업 제거 기능이 없다.')
 p.processor.plan_turn=plan;p.processor.review_turn=review;p.processor.repair_turn=repair
 p.processor._enable_turn_repair=True;p.processor._explicit_repair_for_tests=True;p.processor.assess=None
 return s,plans,reviews,repairs


def test_rejected_duplicate_can_replan_to_independently_reviewed_noop(tmp_path):
 p,_=ready_project(tmp_path);s,plans,reviews,repairs=configure(p)
 old=s.model_dump();budget=RecoveryBudget()
 out=process_turn(p.processor,s,TEXT,budget=budget)
 assert not out.input_rejected and out.source_review_verified
 assert p.template.export(out.state)==p.template.export(s)
 assert s.model_dump()==old
 assert len(plans)==3 and len(reviews)==2 and repairs
 assert 'turn_semantic:' in str(plans[-1]['recovery_feedback'])
 assert budget.remaining>=0

@pytest.mark.parametrize('pending',[False,True])
def test_real_graph_noop_recovery_continues_to_generation(tmp_path,pending):
 p,m=ready_project(tmp_path);s,plans,reviews,repairs=configure(p)
 if pending:
  s.input_requests=[PendingInput(id='I0001',text=TEXT,digest=sha256(TEXT.encode()).hexdigest(),reason='지난 검증 실패')]
  p._commit(s)
 with patch('document.document_flow.generate_document',return_value={'docx':'x','pdf':'y','status':'pending'}) as generate:
  out=p.chat(GENERATE+' '+TEXT)
 assert all(a['status']=='success' for a in out['actions'])
 generate.assert_called_once()
 assert not any(r.status=='pending' for r in p.read().input_requests)
 assert p.template.export(p.read())['policies']['open_considerations']==[DEFER]
 m.assert_not_called()


def test_reviewer_rejection_never_becomes_automatic_success(tmp_path):
 p,_=ready_project(tmp_path);s,plans,reviews,repairs=configure(p,bad_review=True)
 out=process_turn(p.processor,s,TEXT)
 assert out.input_rejected and p.template.export(out.state)==p.template.export(s)
 assert len(plans)<=6


def test_exhausted_shared_budget_still_fails_closed(tmp_path):
 p,_=ready_project(tmp_path);s,plans,reviews,repairs=configure(p)
 out=process_turn(p.processor,s,TEXT,budget=RecoveryBudget(remaining=0))
 assert out.input_rejected and len(plans)==1


@pytest.mark.parametrize('reject_second_window', [False, True])
def test_turn_publishes_windows_only_after_all_are_reviewed(tmp_path, reject_second_window):
    project, _ = ready_project(tmp_path)
    original = project.read()
    original.questions = []
    original.deferred_questions = []
    snapshot = original.model_dump()
    first = '운영팀이 매주 현황을 점검한다.'
    second = '점검 결과를 운영 회의에 공유한다.'
    text = first + '\n' + second
    calls = []

    def plan(payload):
        message = payload['source_text']
        calls.append(('plan', message))
        if message == second:
            assert first in payload['requirements']['policies']['open_considerations']
        return TurnPlan(intent='requirements', operations=[
            TurnOperation(action='extend', path='policies.open_considerations',
                          value=[message], quotes=[message]),
        ])

    def review(payload):
        message = payload['source_text']
        calls.append(('review', message))
        invalid = reject_second_window and message == second
        return TurnReview(valid=not invalid, issues=['두 번째 구간 반려'] if invalid else [],
                          reviewed_targets=payload['required_review_targets'])

    project.processor.plan_turn = plan
    project.processor.review_turn = review
    spans = [(0, len(first)), (len(first) + 1, len(text))]
    budget = RecoveryBudget(remaining=0)
    with patch('storage.file_reader.windows', return_value=spans):
        result = process_turn(project.processor, original, text, budget=budget)

    assert calls == [('plan', first), ('review', first), ('plan', second), ('review', second)]
    assert original.model_dump() == snapshot
    assert budget.remaining == 0
    if reject_second_window:
        assert result.input_rejected and result.state.model_dump() == snapshot
    else:
        assert result.source_review_verified and result.request_verified
        considerations = project.template.export(result.state)['policies']['open_considerations']
        assert first in considerations and second in considerations


@pytest.mark.parametrize('allow_alignment', [True, False, pytest.param(None, id='usage-limit')])
def test_answer_target_alignment_keeps_its_review_contract(tmp_path, allow_alignment):
    from core.planning_schema import Question, Target, TurnQuestionDecision
    from updates.answer_flow import QuestionTargetAlignment

    project, _ = ready_project(tmp_path)
    original = project.read()
    original.questions = [Question(
        id='Q0900', kind='clarify', text='운영팀의 점검 주기를 정해 줘.',
        answer_hint=Target(path='policies.eligibility_and_permissions'),
    )]
    original.next_question = 901
    text = '운영팀이 매주 현황을 점검한다.'
    path = 'policies.open_considerations'
    alignments = []

    project.processor.plan_turn = lambda _: TurnPlan(intent='answer', operations=[
        TurnOperation(action='answer', path=path, value=[text], quotes=[text], reply_to='Q0900'),
    ], question_decisions=[TurnQuestionDecision(question_id='Q0900', status='answered')])

    def align(payload):
        assert payload['proposed_target']['path'] == path
        if allow_alignment is None:
            raise ModelError('GPT 실행 한도에 도달했어요.', kind=GPT_USAGE_BUDGET_EXHAUSTED,
                             issues=['estimated_token_limit'])
        return QuestionTargetAlignment(aligned=allow_alignment, reason='답변은 운영 점검 주기에 관한 것이다.')

    def review(payload):
        alignments.append(payload['question_target_alignments'])
        return TurnReview(valid=True, issues=[], reviewed_targets=payload['required_review_targets'])

    project.processor.align_question_target = align
    project.processor.review_turn = review
    result = process_turn(project.processor, original, text, budget=RecoveryBudget(remaining=0))

    if allow_alignment:
        assert result.source_review_verified and not result.input_rejected
        assert alignments[0]['Q0900']['verified_target']['path'] == path
    else:
        assert result.input_rejected and result.state == original
        assert not alignments
        assert result.usage_limit == ('estimated_token_limit' if allow_alignment is None else None)


def test_supporting_answer_cannot_clear_unrelated_field(tmp_path):
    from core.planning_schema import Question, Target, TurnQuestionDecision

    project, _ = ready_project(tmp_path)
    original = project.read()
    target = 'policies.open_considerations'
    original.questions = [Question(id='Q0900', kind='clarify', text='운영팀 점검 주기를 정해 줘.',
                                   answer_hint=Target(path=target))]
    original.next_question = 901
    first, second = '운영팀이 매주 현황을 점검한다.', '기존 권한을 제거한다.'
    project.processor.plan_turn = lambda _: TurnPlan(intent='answer', operations=[
        TurnOperation(action='answer', path=target, value=[first], quotes=[first], reply_to='Q0900'),
        TurnOperation(action='clear', path='policies.eligibility_and_permissions',
                      value=None, quotes=[second], reply_to='Q0900'),
    ], question_decisions=[TurnQuestionDecision(question_id='Q0900', status='answered')])
    events = []
    result = process_turn(project.processor, original, f'{first} {second}',
                          trace=lambda event, data: events.append((event, data)),
                          budget=RecoveryBudget(remaining=0))
    assert result.input_rejected and result.state == original
    assert any('supporting_answer_cannot_delete_or_replace' in data['issues']
               for event, data in events if event == 'turn_rejected'), events[-1]


@pytest.mark.parametrize('remaining', [1, 2])
def test_gpt_usage_stop_during_partial_repair_preserves_its_reason(tmp_path, remaining):
    project, _ = ready_project(tmp_path)
    original, _, _, _ = configure(project)
    snapshot = original.model_dump()
    calls = []

    def plan(_):
        calls.append('plan')
        return TurnPlan(intent='requirements', operations=[
            TurnOperation(action='extend', path='policies.open_considerations',
                          value=['개발 단계에서 결정한다.'], quotes=[TEXT]),
        ])

    def repair(payload):
        calls.append('repair')
        if not payload.get('recovery_feedback'):
            raise ModelError('부분 교정 응답 형식 오류', kind='response_schema')
        raise ModelError('GPT 실행 한도에 도달했어요.', kind=GPT_USAGE_BUDGET_EXHAUSTED,
                         issues=['http_attempt_limit'])

    project.processor.plan_turn = plan
    project.processor.repair_turn = repair
    budget = RecoveryBudget(remaining=remaining)
    result = process_turn(project.processor, original, TEXT, budget=budget)

    assert calls == ['plan', 'repair', 'repair']
    assert budget.remaining == remaining - 1
    assert result.input_rejected and not result.request_verified
    assert result.state.model_dump() == original.model_dump() == snapshot
    assert result.usage_limit == 'http_attempt_limit'
