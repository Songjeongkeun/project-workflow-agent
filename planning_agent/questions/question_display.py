# 보류 중인 질문의 실제 내용과 재개 안내를 사용자에게 표시한다.


# 현재 보류된 질문의 내용과 재개 방법을 표시한다.
def deferred_message(state):
    from core.planning_logic import question_text
    latest={e.token:e for e in state.required_answer_history}
    rows={q.id:q for q in state.deferred_questions}
    for e in latest.values():
        if e.status=='deferred' and e.question.id not in rows and not any(q.id==e.question.id for q in state.questions):
            rows[e.question.id]=e.question
    return ('보류한 질문이에요.\n'+'\n'.join(f'{i}. {question_text(state,q)}' for i,q in enumerate(rows.values(),1))
            if rows else '보류한 질문이 없어요.')

