"""필수 질문의 입력 구성, 검토 및 상태 반영을 처리한다."""

from core.model_runtime import ModelError, model_error_kind, run_model_stage
from core.planning_schema import validate_state
from questions.decision_flow import assessment_issue
from questions.required_check import (
    QuestionSemanticReview,
    RequiredAssessment,
    apply_question_decisions,
    assessment_questions,
    dynamic_targets,
    essential_fallback_questions,
    prune_advisory_questions,
    question_decision_issues,
    question_review_issues,
    register_dynamic_questions,
    register_questions,
    requirement_sufficient,
)


def _question_request(template, state, original, document, candidates, text):
    """질문 검토 입력과 해당 입력의 허용 범위를 검사하는 함수를 만든다."""
    active_ids = {q.id for q in state.questions}
    deferred_ids = {q.id for q in state.deferred_questions}
    latest_by_id = {event.question.id: event for event in state.required_answer_history}
    answered = {qid: event for qid, event in latest_by_id.items()
                if event.status == 'answered' and qid not in active_ids and qid not in deferred_ids}
    targets = dynamic_targets(template, state)
    allowed = {(candidate['key'], candidate.get('row_id')) for candidate in candidates}
    payload = {
        'requirements':document,
        'candidates':candidates,
        'existing_questions':[{'id':q.id,'text':q.text,'kind':q.kind,'target':(q.target or q.answer_hint).model_dump() if q.target or q.answer_hint else None, 'reason':state.dynamic_question_reasons.get(q.id), 'priority':state.question_priorities.get(q.id)} for q in state.questions],
        'dynamic_targets':[dict(t.model_dump(), label=state.rows[t.item].label if t.item else None,
                                public_id=state.public_ids.get(t.item))
                           for t in sorted(targets,key=lambda t:t.key())],
        'source_basis':list(dict.fromkeys(
            ref.quote for item in [*state.questions, *state.deferred_questions, *state.cells.values()] for ref in item.evidence
        )),
        'answered_questions':[{'id':e.question.id,'text':e.question.text,'answer':e.raw_answer,
                               'target':(e.question.target or e.question.answer_hint).model_dump()
                                       if e.question.target or e.question.answer_hint else None}
                              for e in state.required_answer_history if answered.get(e.question.id) is e],
        'deferred_questions':[q.model_dump(mode='json') for q in state.deferred_questions],
        'deferred':list(state.deferred_required),
        'user_message':text,
    }

    # 허용된 필수 질문 대상과 질문 형식을 검사한다.
    def check_questions(candidate):
        issues = []
        seen = set()
        for i, q in enumerate(candidate.questions):
            if (('decision_topics' in q.model_fields_set and len(q.decision_topics) != 1)
                    or any(not t.strip() for t in q.decision_topics)):
                issues.append(f'questions[{i}]:single_decision_required')
            key = (q.key, q.row_id)
            token = f'{q.key}:{q.row_id}' if q.row_id else q.key
            if q.key in ('done','technology') or requirement_sufficient(document, token):
                continue
            if key not in allowed:
                issues.append(f'questions[{i}]:invalid_target')
            if not 5 <= len(q.question.strip()) <= 350:
                issues.append(f'questions[{i}]:invalid_length')
            if key in seen:
                issues.append(f'questions[{i}]:duplicate_target')
            seen.add(key)
        for i, q in enumerate(candidate.dynamic_questions):
            if issue := assessment_issue(template,state,q,targets):
                issues.append(f'dynamic_question[{i}]:{issue}')
        decision_seen = set()
        for d in candidate.existing_decisions:
            confirms_answer = not d.needed and d.question_id in answered
            if d.question_id in decision_seen or (d.question_id not in active_ids and not confirms_answer):
                issues.append('invalid_existing_question')
            decision_seen.add(d.question_id)
        issues.extend(question_decision_issues(state,candidate,original))
        return issues
    return payload, check_questions


def _assess_questions(processor, state, original, document, candidates, payload, check_questions,
                      budget, trace, *, incremental):
    """필수 질문을 평가하고 필요한 경우 독립 검토를 거친다."""
    template = processor.template
    if (getattr(processor,'use_simple_questions',False)
            and processor.assess == processor.model.assess
            and processor.review_questions == processor.model.review_questions):
        from questions.simple_questions import assess_simple
        assessment=assess_simple(processor.model,payload,template,state,original,budget,trace,check_questions,
            incremental=incremental)
    else:
        assessment = run_model_stage(processor.assess, payload, RequiredAssessment, 'required_questions',
                                     trace=trace, budget=budget, check=check_questions, preserve_rejected=True)
        if processor.require_quality_audits or (assessment_questions(assessment) and (processor.require_semantic_audits or processor.review_questions is not None)):
            if processor.review_questions is None:
                raise ModelError('질문 의미 검토 모델이 없어.',kind='candidate_validation')
            original_assessment=assessment
            if trace:
                trace('question_generation',{'response':assessment.model_dump(mode='json')})
            review_payload={
                'requirements':document,'source_basis':payload['source_basis'],
                'user_message':payload['user_message'],
                'known_facts':{key:cell.value for key,cell in state.cells.items() if cell.value is not None},
                'existing_questions':payload['existing_questions'],'answered_questions':payload['answered_questions'],
                'deferred_questions':payload['deferred_questions'],'dynamic_targets':payload['dynamic_targets'],
                'fixed_candidates':candidates,
                'questions':[{'input_key':key,'candidate':q.model_dump(mode='json',exclude={'decision_topics'})}
                             for key,q in assessment_questions(assessment).items()],
                'existing_decisions':[d.model_dump(mode='json') for d in assessment.existing_decisions],
            }
            # 질문 검토 결과의 대상·근거·기존 질문과의 중복을 확인한다.
            def check_question_review(verdict):
                issues=question_review_issues(original_assessment,verdict,review_payload['known_facts'],
                    required=processor.require_quality_audits,
                    require_all_areas=processor.require_detailed_receipts)+check_questions(verdict.assessment)
                prior_texts={q['text'].strip() for group in ('existing_questions','answered_questions','deferred_questions')
                             for q in review_payload[group]}
                outputs=assessment_questions(verdict.assessment)
                if any(m.output_key in outputs and outputs[m.output_key].question.strip() in prior_texts
                       for m in verdict.missing_questions):
                    issues.append('question_review_restored_existing_question')
                return issues
            verdict=run_model_stage(processor.review_questions,review_payload,QuestionSemanticReview,'review_questions',
                trace=trace,budget=budget,check=check_question_review)
            assessment=verdict.assessment
            if trace:
                trace('question_semantic_review',{'response':verdict.model_dump(mode='json')})
    return assessment


def _apply_assessment(template, state, original, document, candidates, result, assessment,
                      check_questions, added, trace):
    """질문 변경을 복사본에 적용하고 상태를 검증한다."""
    trial = state.model_copy(deep=True)
    issues = check_questions(assessment)
    critical = any(issue.startswith(('dynamic_question[','existing_question_requires_new_evidence:')) or issue == 'invalid_existing_question'
                   for issue in issues)
    trial.assessment_pending = critical
    if not issues:
        apply_question_decisions(trial,document,assessment,original)
        from questions.simple_questions import apply_question_revisions
        apply_question_revisions(trial,assessment)
    dynamic_added=register_dynamic_questions(template,trial,assessment,original)
    if critical:
        result.reviews.append('중요 결정의 대상이나 근거를 검증하지 못했어. /propose로 다시 검토할 수 있어.')
    if trace:
        allowed_dynamic = dynamic_targets(template, trial)
        for item in assessment.dynamic_questions:
            issue = assessment_issue(template, trial, item, allowed_dynamic)
            if issue:
                trace('dynamic_question_filtered', {'path':item.path,'row_id':item.row_id,'reason':issue})
    added[:] = dynamic_added + register_questions(trial, document, candidates, assessment)
    from questions.question_policy import apply_question_tiers
    apply_question_tiers(trial,assessment,trace)
    from questions.question_policy import termination_readiness
    readiness=termination_readiness(trial,document)
    if trace:
        trace('question_termination_audit',readiness)
    validate_state(template, trial)
    return trial


def process_questions(processor, result, original, document, candidates, text, budget, *,
                      trace=None, answer_handled=False, incremental=False):
    """질문 검토 결과를 반영하고 기본 필수 질문을 등록한다."""
    template = processor.template
    if trace:
        trace('graph_node', {'node':'question','status':'start'})
    state = result.state
    if not answer_handled:
        prune_advisory_questions(state, original)
    payload, check_questions = _question_request(template, state, original, document, candidates, text)
    assessment = None
    added = []
    try:
        assessment = _assess_questions(
            processor, state, original, document, candidates, payload, check_questions,
            budget, trace, incremental=incremental,
        )
        state = _apply_assessment(template, state, original, document, candidates, result,
                                  assessment, check_questions, added, trace)
        result.state = state
    except Exception as exc:
        assessment = None
        state.assessment_pending = True
        result.reviews.append('필수 요구사항 추가 질문 검토를 완료하지 못했어.')
        if trace:
            trace('required_question_error', {'type':type(exc).__name__, 'kind':model_error_kind(exc),
                'failed_stage':getattr(exc,'failed_stage',None),'issues':list(getattr(exc,'issues',())),'source_review_verified':result.source_review_verified})
    finally:
        fallback_added = []
        try:
            trial = state.model_copy(deep=True)
            fallback = essential_fallback_questions(document, candidates, trial)
            fallback_added = register_questions(trial, document, candidates, fallback)
            validate_state(template, trial)
            result.state = trial
        except Exception as exc:
            result.reviews.append('필수 요구사항 최소 질문 생성에 실패했어.')
            if trace:
                trace('required_fallback_error', {'type':type(exc).__name__})
        if trace:
            trace('required_fallback', {'added':fallback_added, 'reason':'explicit_missing_essential_only'})
            trace('required_questions', {
                'generated':added, 'fallback_generated':fallback_added,
                'status':'completed' if assessment is not None else 'assessment_failed',
                'response':assessment.model_dump(mode='json') if isinstance(assessment, RequiredAssessment) else None,
            })
