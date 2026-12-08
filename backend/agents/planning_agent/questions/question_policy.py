# 검토된 질문 중요도를 반영하고 필수 정보와 검토 상태를 기준으로 질문 종료 여부를 판단한다.

from questions.required_check import question_key, KEYS


# LLM이 분류한 질문 중요도의 참조를 확인하고 질문 생명주기는 직접 바꾸지 않는다.
def validate_queue_tiers(tiers,state):
    active={q.id:q for q in state.questions}
    deferred={q.id:q for q in state.deferred_questions}
    seen=set();issues=[]
    for item in tiers:
        qid=item.question_id
        if qid in seen or not item.reason.strip():
            issues.append('invalid_question_tier:'+qid)
        elif qid in active:
            if item.tier!='P0' and (active[qid].kind=='conflict' or
                    (question_key(active[qid]) or '').split(':',1)[0] in KEYS):
                issues.append('blocking_question_cannot_be_deferred:'+qid)
        elif qid in deferred:
            if item.tier=='P0':
                issues.append('deferred_question_requires_reopening:'+qid)
        else:
            issues.append('invalid_question_tier:'+qid)
        seen.add(qid)
    return issues


# 선택 질문을 대기열에서 보류로 옮기며 기존 ID와 이력을 보존한다.
def apply_question_tiers(state,assessment,trace=None):
    from core.planning_schema import Target
    approved={x['question_id']:x for x in getattr(assessment,'_queue_tiers',[])}
    fresh=getattr(assessment,'_new_question_tiers',[])
    for q in list(state.questions):
        token=question_key(q)
        if q.kind=='conflict' or (token and token.split(':',1)[0] in KEYS):
            continue
        decision=approved.get(q.id)
        if decision is None:
            target=q.target or q.answer_hint
            for entry in fresh:
                t=entry['target']
                if 'fixed' in t or entry['question'].strip()!=q.text.strip():
                    continue
                if target==Target(path=t['path'],item=t.get('item')):
                    decision=entry
                    break
        if not decision or decision['tier']=='P0':
            continue
        state.questions.remove(q)
        if not any(old.id==q.id for old in state.deferred_questions):
            state.deferred_questions.append(q)
        if trace:
            trace('question_tier_deferred',{'id':q.id,'tier':decision['tier'],
                'reason':decision.get('reason','optional_decision')})
    return not state.questions


# 필수 정보와 검토 상태를 확인해 질문 단계를 종료할 수 있는지 판단한다.
def termination_readiness(state, document):
    from questions.required_check import missing_candidates, missing_required_proposals
    blockers=[]
    if missing_candidates(document,state) or any(t.split(':', 1)[0] in KEYS for t in state.deferred_required):
        blockers.append('missing_mandatory_requirements')
    if any(q.kind=='conflict' for q in state.questions):
        blockers.append('unresolved_conflict')
    if state.questions:
        blockers.append('active_p0_or_unreviewed_questions')
    if state.assessment_pending:
        blockers.append('assessment_pending')
    return {'ready':not blockers,'blockers':blockers,
            'active_questions':len(state.questions),
            'deferred_questions':len(state.deferred_questions),
            'missing_required_proposals':missing_required_proposals(document,state)}
