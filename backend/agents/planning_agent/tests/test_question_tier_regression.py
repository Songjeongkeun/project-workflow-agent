# 질문 우선순위 오류의 재발을 방지하는 테스트를 정의한다.
import unittest
from types import SimpleNamespace
from questions.question_policy import validate_queue_tiers, apply_question_tiers
from questions.simple_questions import QueueTier
from core.planning_schema import Target


def question(qid, kind='missing', path='data_rules.storage_and_management'):
    # 질문 테스트 데이터를 만든다.
    return SimpleNamespace(id=qid, kind=kind, target=Target(path=path), answer_hint=None,
                           text='질문 '+qid)


def tier(qid, name='P1', reason='개발 전에 확인이 필요한 선택 정책이다.'):
    # 질문 우선순위 테스트 데이터를 만든다.
    return QueueTier(question_id=qid, tier=name, reason=reason)


class QuestionTierRegression(unittest.TestCase):
    def make_state(self, active=(), deferred=()):
        # 테스트용 상태를 만든다.
        return SimpleNamespace(questions=list(active), deferred_questions=list(deferred))

    def test_reported_incident_deferred_p1_p1(self):
        # 보류된 P1 질문의 실제 오류 사례를 검사한다.
        state=self.make_state(deferred=(question('Q0001'), question('Q0002')))
        self.assertEqual(validate_queue_tiers([tier('Q0001'), tier('Q0002')], state), [])
        initial_ids=[q.id for q in state.deferred_questions]
        assessment=SimpleNamespace(_queue_tiers=[{'question_id':'Q0001','tier':'P1'},
                                                   {'question_id':'Q0002','tier':'P1'}],
                                   _new_question_tiers=[])
        self.assertTrue(apply_question_tiers(state, assessment))
        self.assertEqual([q.id for q in state.deferred_questions],initial_ids)
        self.assertEqual(state.questions,[])

    def test_active_optional_question_can_be_deferred(self):
        # 활성 선택 질문의 보류를 검사한다.
        state=self.make_state(active=(question('Q0003'),))
        self.assertEqual(validate_queue_tiers([tier('Q0003')],state),[])
        assessment=SimpleNamespace(_queue_tiers=[{'question_id':'Q0003','tier':'P1'}],_new_question_tiers=[])
        self.assertTrue(apply_question_tiers(state,assessment))
        self.assertEqual([q.id for q in state.deferred_questions],['Q0003'])

    def test_deferred_p0_requires_explicit_reopen(self):
        # 보류된 P0 질문은 명시적으로 다시 열어야 하는지 검사한다.
        state=self.make_state(deferred=(question('Q0001'),))
        self.assertEqual(validate_queue_tiers([tier('Q0001','P0')],state),
                         ['deferred_question_requires_reopening:Q0001'])

    def test_unknown_question_fails(self):
        # 존재하지 않는 질문을 거절하는지 검사한다.
        self.assertEqual(validate_queue_tiers([tier('Q9999')],self.make_state()),
                         ['invalid_question_tier:Q9999'])

    def test_answered_question_is_not_deferred(self):
        # 답변 완료 질문을 보류하지 않는지 검사한다.
        self.assertEqual(validate_queue_tiers([tier('Q0003')],self.make_state()),
                         ['invalid_question_tier:Q0003'])

    def test_duplicate_reference_fails(self):
        # 중복 참조를 거절하는지 검사한다.
        state=self.make_state(deferred=(question('Q0001'),))
        self.assertEqual(validate_queue_tiers([tier('Q0001'),tier('Q0001')],state),
                         ['invalid_question_tier:Q0001'])

    def test_empty_reason_fails(self):
        # 빈 사유를 거절하는지 검사한다.
        state=self.make_state(deferred=(question('Q0001'),))
        self.assertEqual(validate_queue_tiers([tier('Q0001',reason=' ')],state),
                         ['invalid_question_tier:Q0001'])

    def test_active_conflict_cannot_be_deferred(self):
        # 활성 충돌 질문의 보류를 차단하는지 검사한다.
        state=self.make_state(active=(question('Q0007',kind='conflict'),))
        self.assertEqual(validate_queue_tiers([tier('Q0007')],state),
                         ['blocking_question_cannot_be_deferred:Q0007'])

    def test_active_p0_preserved(self):
        # 활성 P0 질문을 보존하는지 검사한다.
        state=self.make_state(active=(question('Q0009'),))
        self.assertEqual(validate_queue_tiers([tier('Q0009','P0')],state),[])
        assessment=SimpleNamespace(_queue_tiers=[{'question_id':'Q0009','tier':'P0'}],_new_question_tiers=[])
        self.assertFalse(apply_question_tiers(state,assessment))
        self.assertEqual([q.id for q in state.questions],['Q0009'])

    def test_deferred_p2_allowed_without_state_change(self):
        # 보류 P2 질문을 상태 변경 없이 허용하는지 검사한다.
        state=self.make_state(deferred=(question('Q0001'),))
        self.assertEqual(validate_queue_tiers([tier('Q0001','P2')],state),[])
        self.assertEqual([q.id for q in state.deferred_questions],['Q0001'])


if __name__ == '__main__':
    unittest.main()
