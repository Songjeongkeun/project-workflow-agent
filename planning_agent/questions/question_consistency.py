# 이번 변경으로 함께 해소되는 관련 질문의 근거를 검토하고 상태에 반영한다.

from questions.required_check import record_required


# 함께 해소되는 관련 질문의 대상과 새 근거가 실제 변경에 맞는지 검토한다.
def verify_related_resolutions(before, candidate, plan, resolutions, source_text):
    active = {q.id: q for q in before.questions}
    remaining = {q.id for q in candidate.questions}
    primary = set()
    for decision in plan.question_decisions:
        if decision.status != 'answered' or decision.question_id not in active:
            continue
        q = active[decision.question_id]
        primary_target = q.target or q.answer_hint
        if primary_target is not None and any(
            op.reply_to == q.id and op.path == primary_target.path
            and op.item == primary_target.item for op in plan.operations
        ):
            primary.add(primary_target.key())
    accepted, errors, seen = [], [], set()
    for item in resolutions:
        qid = item.question_id
        q = active.get(qid)
        if (qid in seen or q is None or qid not in remaining
                or q.kind == 'conflict' or not (q.target or q.answer_hint)
                or (q.target or q.answer_hint).key() not in primary):
            errors.append('invalid_related_question_resolution:' + qid)
        elif (not item.reason.strip() or len(item.reason) > 1200
                or not item.quote.strip() or item.quote not in source_text):
            errors.append('ungrounded_related_question_resolution:' + qid)
        else:
            accepted.append(q)
        seen.add(qid)
    return accepted, errors


# 검증된 관련 질문의 해결 상태를 이력과 함께 반영한다.
def apply_related_resolutions(candidate, questions, source_text):
    for q in questions:
        matches = [x for x in candidate.questions if x.id == q.id]
        if len(matches) != 1:
            raise ValueError('related_question_not_active:' + q.id)
        candidate.questions = [x for x in candidate.questions if x.id != q.id]
        record_required(candidate, q, 'answered', source_text)
