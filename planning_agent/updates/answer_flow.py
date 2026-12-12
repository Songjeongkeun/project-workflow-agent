# 추가 입력·질문 답변·수정·삭제 요청을 모델 계획과 독립 검토를 거쳐 기존 상태에 반영한다.


from collections.abc import Callable
from dataclasses import dataclass, field
import re
from typing import Literal, TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from core.model_runtime import GPT_USAGE_BUDGET_EXHAUSTED, ModelError, RecoveryBudget, run_model_stage
from core.planning_schema import (ProjectState, Proposal, TurnPlan, IDENTITIES, FEATURE_LINK_PATHS,
                             ensure_public_ids, SYSTEM_OWNED_PATHS, Question, Target)
from core.planning_logic import Source, TurnResult, apply_batch, context, source_evidence, review_segments
from questions.required_check import question_key, record_required, latest_required
from storage.evidence_store import turn_operation_grounding
from extraction.response_normalization import normalize_turn_plan, normalize_supporting_operation, confirmed_numeric_support
from extraction.unified_validation import validate_candidate_transition, validate_turn_candidate
from extraction.unified_correction import repair_turn_candidate, reviewed_relation_repair_targets

if TYPE_CHECKING:
    from extraction.completion_coverage import CompletionAuditor
    from planning_agent import PlanningProcessor


# 질문과 대상의 일치 여부만 독립 승인하며 모델이 대상을 임의로 바꾸지 못하게 한다.
class QuestionTargetAlignment(BaseModel):
    model_config = ConfigDict(extra='forbid')
    aligned: bool
    reason: str

# 모델 응답 스키마에 쓰이는 기존 설명값은 실행 메타데이터로 유지한다.
QuestionTargetAlignment.__doc__ = 'Independent approval only; never a model-owned target rewrite.'


QUESTION_ALIGNMENT_PROMPT = """독립 검토: 이미 저장된 질문의 답변 경로가 질문의 의미와 일치하지 않는지를 검사한다.
질문의 실제 문장, 기존 저장 대상, 사용자의 최신 원문, 변경안의 proposed_target/value를 함께 대조한다.
모델이 제안한 다른 필드에 사용자가 명시적으로 답한 사실을 저장하는 것이 정확하고, 기존 질문에
저장된 대상이 질문의 의미와 명백히 어긋나는 경우에만 aligned=true다.
현재 질문과 무관한 기능, 원문에 없는 추가/삭제, 다른 질문의 답변, 단순히 필드가 가까운 경우,
모호하거나 상충하는 경우는 false다. 기존 데이터나 질문 내용의 임의 변경을 승인하지 않는다.
boolean aligned와 구체적인 reason만 반환한다. Python이 모든 실제 변경과 근거를 별도 검증한다."""


# 사용자가 정한 기술과 선택 이유를 담는다.
class TechnologyDetail(BaseModel):
    model_config = ConfigDict(extra='forbid')
    choice: str
    area: str | None = None
    reason: str | None = None


# 사용자 답변에서 확인된 결정과 값 및 기술 정보를 담는다.
class AnswerInterpretation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    decision: Literal['answered', 'deferred', 'clarify']
    spans: list[str] = Field(default_factory=list)
    tech_choice: str | None = None
    tech_choices: list[str] = Field(default_factory=list)
    tech_details: list[TechnologyDetail] = Field(default_factory=list)
    note: str | None = None


# 명시적인 수정 명령 구문만 식별한다.
def is_explicit_edit(text):
    return bool(re.match(r'^\s*/(?:edit|new)\b', text, re.I))


_EXPLICIT_QUESTION_ID = re.compile(r'(?<![A-Za-z0-9])Q\d{4,}(?!\d)', re.I)


# 현재 답변 가능한 질문의 대상과 문맥을 구성한다.
def active_reply_context(state, text):
    if not state.questions or is_explicit_edit(text) or _EXPLICIT_QUESTION_ID.search(text):
        return None
    active = state.questions[0]
    concise = text.strip()
    if len(concise) > 24 or len(concise.split()) > 5:
        return None
    if not re.match(r'^(?:응|웅|네|넵|예|ㅇㅇ|아니|아뇨|ㄴㄴ|맞아|그렇게|제외|포함|삭제|허용|불허|필요|불필요)(?:\b|\s|$|해|할|하지)', concise, re.I):
        return None
    return active.id


# 저장된 질문 번호나 확인 키로 질문을 다시 연다.
def resume_required(processor, original, text):
    result = TurnResult(state=original.model_copy(deep=True))
    address = re.sub(r'^\s*/resume\s*', '', text, flags=re.I).strip()
    question = next((q for q in original.deferred_questions if q.id == address.upper()), None)
    if question is None:
        event = next((e for e in reversed(original.required_answer_history)
                      if e.question.id == address.upper() or e.token.lower() == address.lower()), None)
        if event and (event.status in ('cancelled', 'superseded')
                      or latest_required(original,event.token).question.id != event.question.id):
            result.reviews.append('종료되거나 다른 질문으로 대체된 이력은 다시 열 수 없어.')
            return result
        question = event.question if event else None
    if question is None:
        token = address.lower()
        key, separator, public = token.partition(':')
        token = key + ':' + public.upper() if separator else key
        if token in original.deferred_required + original.resolved_required:
            paths = {'purpose':'overview.summary', 'users':'user_problem.target_users',
                     'platform':'release_scope.supported_platforms',
                     'behavior':'release_scope.features.behavior_and_value',
                     'scope':'release_scope.features.included_in_release',
                     'done':'release_scope.features.done_criteria'}
            rid = next((rid for rid,fid in original.public_ids.items() if fid == public.upper()), None) if separator else None
            if ((key in ('features','technology') and not separator)
                    or (key in ('purpose','users','platform') and not separator)
                    or (key in ('behavior','scope','done') and separator and rid)):
                target = Target(path=paths[key],item=rid) if key in paths else None
                used = {q.id for q in [*original.questions,*original.deferred_questions,*original.retired_optional_questions]}
                used.update(e.question.id for e in original.required_answer_history)
                number = original.next_question
                while f'Q{number:04d}' in used:
                    number += 1
                question = Question(id=f'Q{number:04d}',kind='missing',target=target,
                                    text=f'[필수확인:{token}] 이 항목을 다시 확인해 줘.')
    if question is None:
        result.reviews.append('다시 열 질문의 Q번호를 확인해 줘.')
        return result
    qid = question.id
    target = question.target or question.answer_hint
    if target and target.item and target.item not in original.rows:
        result.reviews.append('삭제된 항목의 질문은 다시 열 수 없어.')
        return result
    if any(q.id == qid for q in original.questions):
        result.updates.append(f'{qid} 질문은 이미 열려 있어.')
        return result
    state = result.state
    token = question_key(question)
    state.deferred_questions = [q for q in state.deferred_questions if q.id != qid]
    state.deferred_required = [value for value in state.deferred_required if value != token]
    state.resolved_required = [value for value in state.resolved_required if value != token]
    if not any(q.id == qid for q in state.questions):
        state.questions.append(question.model_copy(deep=True))
    record_required(state, question, 'reopened', text)
    result.saved = 1
    result.updates.append(f'{qid} 질문을 다시 열었어.')
    return result


# 질문의 대상이 현재 요구사항의 유효한 필드인지 검사한다.
def _valid_question_target(processor, state, target):
    if target.path not in processor.fields or target.path in SYSTEM_OWNED_PATHS:
        return False
    parent = target.path.rpartition('.')[0]
    if parent not in processor.template.rows:
        return target.item is None
    row = state.rows.get(target.item) if target.item else None
    return row is not None and row.path == parent


# 사용자의 확인 답변에서 변경할 실제 요구사항 대상을 찾는다.
def _infer_clarified_edit_target(processor, before, question, writes, text):
    from core.planning_logic import locate

    if (question.kind != 'clarify' or question.target or question.answer_hint
            or not question.text or not any(q.id == question.id for q in
                [*before.questions, *before.deferred_questions])):
        return None
    row_writes = [op for op in writes if op.item is not None]
    if len(row_writes) != 1:
        return None
    op = row_writes[0]
    target = Target(path=op.path, item=op.item)
    row = before.rows.get(op.item)
    if (op.action != 'replace' or not row or not _valid_question_target(processor, before, target)
            or target.key() not in before.cells
            or op.path == f'{row.path}.{IDENTITIES[row.path]}'
            or not locate(question.text, row.label)
            or not any(locate(quote, row.label) for quote in op.quotes)):
        return None
    matches = [rid for rid, known_row in before.rows.items()
               if known_row.path == row.path and locate(text, known_row.label)]
    return target if matches == [op.item] else None


# 입력 구간 하나의 변경 후보와 재시도를 검증한다.
@dataclass
class _TurnWindow:
    processor: 'PlanningProcessor'
    original: ProjectState
    before: ProjectState
    source: Source
    start: int
    end: int
    payload: dict
    known: dict[str, Question]
    active_reply: str | None
    explicit_edit: bool
    request_plan_verified: bool
    completion_auditor: 'CompletionAuditor'
    trace: Callable | None
    budget: RecoveryBudget
    trial: TurnResult | None = field(init=False, default=None)
    accepted_plan: TurnPlan | None = field(init=False, default=None)
    review_attempts: int = field(init=False, default=0)
    repair_depth: int = field(init=False, default=0)
    platform_cache: dict = field(init=False, default_factory=dict)

    # 계획을 검증하고 채택할 수 있는 후보만 다음 단계에 제공한다.
    def check(self, plan):
        self.trial = None
        self.accepted_plan = None
        processor, source, before = self.processor, self.source, self.before
        start, end = self.start, self.end
        trace, budget = self.trace, self.budget
        if plan.intent == 'information':
            if (self.request_plan_verified or source.name is not None or self.explicit_edit or self.active_reply
                    or re.search(r'(?:유지|반영)\s*해\s*(?:줘|주세요)|미정.{0,20}(?:남겨|유지)',source.text)
                    or _EXPLICIT_QUESTION_ID.search(source.text) or start != 0 or end != len(source.text)
                    or plan.operations or plan.question_decisions or plan.request_decisions
                    or plan.clarification or plan.clarification_target or plan.proposal_revision or plan.technology_decisions):
                return ['information_must_not_write_or_discard_explicit_input']
            self.trial = TurnResult(state=self.original.model_copy(deep=True), conversation_only=True,
                updates=['조회할 항목을 정확히 확인하지 못했어요. 기능명, 정책, 완료 기준 등 조회할 대상을 구체적으로 알려 주세요. 기존 요구사항은 변경하지 않았어요.'])
            self.accepted_plan = plan
            return []
        if plan.technology_decisions and plan.intent not in ('requirements','answer','mixed'):
            return ['technology_decision_requires_requirements_intent']
        plan, normalization_issues, conversions = normalize_turn_plan(plan, processor.template, before, self.known)
        grounding, grounding_issues = turn_operation_grounding(plan.operations, before, source, start, end)
        if trace and conversions:
            trace('turn_normalized', {'conversions':conversions})
        if normalization_issues or grounding_issues:
            return normalization_issues + grounding_issues
        if plan.proposal_revision is not None or plan.intent == 'proposal_revision':
            if (plan.proposal_revision is None or plan.intent != 'proposal_revision'
                    or plan.operations or plan.question_decisions or plan.clarification):
                return ['proposal_revision_must_not_write_requirements']
            from proposals.proposal_flow import revise_proposal
            candidate = revise_proposal(processor,before,plan.proposal_revision,source,start,end,
                                        trace=trace,budget=budget,request_decisions=plan.request_decisions)
            if candidate.reviews:
                return candidate.reviews
            self.trial = candidate
            self.accepted_plan = plan
            return []
        approved_alignment = {}
        candidate, issues = self._build_candidate(plan, approved_alignment)
        if issues:
            return issues
        if processor.review_turn is None:
            if plan.operations or plan.question_decisions or plan.request_decisions or plan.technology_decisions:
                return ['semantic_review_model_missing']
            self.trial = candidate
            self.accepted_plan = plan
            return []
        review = validate_turn_candidate(self, plan, candidate, grounding, approved_alignment)
        if review is None:
            return ['semantic_review_retry_budget_exhausted']
        if review.semantic_issues:
            return repair_turn_candidate(self, plan, candidate, review)
        candidate.reviewed_project = review.project_review
        candidate.source_review_verified = True
        candidate.request_verified = True
        self.trial = candidate
        self.accepted_plan = plan
        return []

    # 요구사항 변경을 적용하기 전에 답변이 연결될 기존 질문을 확인한다.
    def _bind_questions(self, plan, candidate, approved_question_alignment):
        processor, before, source = self.processor, self.before, self.source
        start, end = self.start, self.end
        trace, budget = self.trace, self.budget
        known, active_reply, explicit_edit = self.known, self.active_reply, self.explicit_edit
        if explicit_edit and (plan.question_decisions or any(op.reply_to for op in plan.operations)):
            return None, ['explicit_edit_cannot_answer_question']
        if active_reply and plan.intent in ('answer', 'defer', 'mixed'):
            answered_elsewhere = [d.question_id for d in plan.question_decisions
                                  if d.question_id != active_reply]
            answered_elsewhere.extend(op.reply_to for op in plan.operations
                                       if op.reply_to and op.reply_to != active_reply)
            if answered_elsewhere:
                return None, [f'active_question_mismatch:현재 화면의 질문은 {active_reply}야. '
                        f'다른 질문 {sorted(set(answered_elsewhere))}에 대한 답변으로 해석하지 마. '
                        '현재 질문에 대한 답이면 그 질문 ID와 target을 쓰고, '
                        '독립 변경이면 reply_to 없이 requirements로 처리해.']
        decisions = {d.question_id:d for d in plan.question_decisions}
        if len(decisions) != len(plan.question_decisions) or any(qid not in known for qid in decisions):
            return None, ['unknown_or_duplicate_question']
        if any(op.reply_to and op.reply_to not in decisions for op in plan.operations):
            return None, ['answer_missing_question_decision']
        bound_questions = {}
        indexed_writes = {qid: [] for qid in decisions}
        for index, operation in enumerate(plan.operations):
            if operation.reply_to:
                indexed_writes[operation.reply_to].append((index, operation))
        for qid, decision in decisions.items():
            q = known[qid].model_copy(deep=True)
            indexed = indexed_writes[qid]
            writes = [op for _, op in indexed]
            if decision.status in ('deferred', 'reopened', 'cancelled') and writes:
                return None, ['non_answer_cannot_write_question_value']
            if decision.status == 'cancelled' and q.kind == 'conflict':
                return None, ['conflict_requires_explicit_answer']
            if decision.status == 'answered' and not writes:
                return None, ['answered_question_requires_bound_operation']
            target = q.target or q.answer_hint
            if target is None and decision.target is None and decision.status == 'answered':
                inferred = _infer_clarified_edit_target(processor, before, q, writes, source.text[start:end])
                if inferred is not None:
                    decision.target = inferred
                    if trace:
                        trace('turn_normalized', {'conversions':[{'question_id':qid,
                            'conversion':'explicit_clarified_row_target', 'target':inferred.model_dump()}]})
            if decision.target is not None:
                if target is not None and target != decision.target:
                    return None, ['cannot_rebind_existing_question_target']
                target = decision.target
                if not _valid_question_target(processor, before, target):
                    return None, ['invalid_question_binding']
                q.answer_hint = target
            bound_questions[qid] = q
            if writes:
                candidate.state.questions = [q if old.id == qid else old for old in candidate.state.questions]
                if not any(old.id == qid for old in candidate.state.questions):
                    candidate.state.questions.append(q)
            if target and writes and not any(op.path == target.path and op.item == target.item for op in writes):
                alternatives = {(op.path, op.item) for op in writes}
                eligible = (q.kind == 'clarify' and q.target is None and q.answer_hint is not None
                            and len(alternatives) == 1 and len(writes) == 1
                            and decision.status == 'answered' and qid in {x.id for x in before.questions}
                            and not explicit_edit and getattr(processor,'align_question_target',None) is not None)
                if not eligible:
                    return None, ['answer_target_mismatch']
                alternate = Target(path=writes[0].path,item=writes[0].item)
                if not _valid_question_target(processor, before, alternate):
                    return None, ['answer_target_mismatch']
                audit_payload = {'question_id': qid, 'question_text': q.text,
                                 'original_target': target.model_dump(mode='json'),
                                 'proposed_target': alternate.model_dump(mode='json'),
                                 'proposed_value': writes[0].value,
                                 'proposed_action': writes[0].action,
                                 'source_text': source.text[start:end],
                                 'existing_requirements': processor.template.export(before)}
                # 질문과 저장 대상이 일치한다는 독립 판정 및 구체적인 이유를 확인한다.
                def alignment_check(verdict):
                    return [] if verdict.aligned and verdict.reason.strip() else ['question_target_alignment_rejected']
                try:
                    audit = run_model_stage(processor.align_question_target,audit_payload,
                        QuestionTargetAlignment,'question_target_alignment',trace=trace,budget=budget,
                        check=alignment_check)
                except ModelError as exc:
                    if exc.kind == GPT_USAGE_BUDGET_EXHAUSTED:
                        raise
                    return None, ['answer_target_mismatch']
                q.answer_hint = alternate
                candidate.state.questions = [q if old.id == qid else old for old in candidate.state.questions]
                bound_questions[qid] = q
                approved_question_alignment[qid] = {'original_target':target.model_dump(mode='json'),
                    'verified_target':alternate.model_dump(mode='json'),'reason':audit.reason}
                if trace:trace('question_target_alignment_approved',{'question_id':qid,
                    **approved_question_alignment[qid]})
            support_issues, support_conversions = [], []
            for index, op in indexed:
                if target is None or (op.path, op.item) == (target.path, target.item):
                    continue
                issues, conversion = normalize_supporting_operation(op, processor.template, before)
                anchors = [primary for primary in writes
                           if (primary.path, primary.item) == (target.path, target.item)]
                if (issues == ['supporting_replacement_removes_existing_numeric_condition']
                        and q.kind == 'clarify' and decision.status == 'answered'
                        and len(anchors) == 1 and processor.review_turn is not None
                        and any(old.id == qid for old in [*before.questions, *before.deferred_questions])
                        and confirmed_numeric_support(op, anchors[0], before, source.text[start:end])):
                    issues, conversion = [], 'confirmed_clarification_numeric_dependency'
                support_issues.extend(issues)
                if conversion:
                    support_conversions.append({'operation_index':index,'conversion':conversion})
            if trace and support_conversions:
                trace('turn_normalized', {'conversions':support_conversions})
            if support_issues:
                return None, list(dict.fromkeys(support_issues))
            if target is None and writes:
                token = question_key(q)
                prefix = {'features':'release_scope.features.', 'technology':'release_scope.tech_stack.'}.get(token)
                if not prefix or any(not op.path.startswith(prefix) for op in writes):
                    return None, ['answer_target_mismatch']
        return (decisions, bound_questions), []

    # 상태의 복사본에 계획을 적용하고 상태 전이를 검사한다.
    def _build_candidate(self, plan, approved_question_alignment):
        processor, before, source = self.processor, self.before, self.source
        start, end = self.start, self.end
        trace, known = self.trace, self.known
        if plan.intent == 'clarify':
            partial = plan.question_decisions
            if (not plan.operations and plan.clarification and not plan.request_decisions
                    and partial and all(d.status == 'partial' and d.target is None
                                    and any(q.id == d.question_id for q in before.questions)
                                    for d in partial)
                    and len({d.question_id for d in partial}) == len(partial)):
                plan.question_decisions = []
                if trace:
                    trace('turn_normalized', {'conversions':['clarify_partial_preserved_question']})
            if (plan.operations or plan.question_decisions or plan.request_decisions
                    or not plan.clarification):
                return None, ['clarification_must_preserve_state']
        candidate = TurnResult(state=before.model_copy(deep=True))
        bindings, issues = self._bind_questions(plan, candidate, approved_question_alignment)
        if issues:
            return None, issues
        decisions, bound_questions = bindings
        operations = []
        derived_counts = []
        for op in plan.operations:
            question = known.get(op.reply_to)
            bound = bound_questions.get(op.reply_to)
            anchor = (bound.target or bound.answer_hint) if bound else None
            supporting = bool(anchor and (op.path != anchor.path or op.item != anchor.item))
            options = [index for index,option in enumerate(question.options,1) if option.value == op.value] if question and question.kind == 'conflict' else []
            choice = options[0] if len(options) == 1 and op.action == 'answer' else None
            proposal = Proposal(action='record' if supporting and op.action=='answer' else op.action, path=op.path, item=op.item, choice=choice,
                                value=None if isinstance(op.value, str) or choice else op.value,
                                quotes=op.quotes, reply_to=None if supporting else op.reply_to, previous_text=op.previous_text,
                                evidence_refs=op.evidence_refs)
            if isinstance(op.value, str) and choice is None:
                proposal._reviewed_text = op.value
            if isinstance(op.value,list):
                proposal._reviewed_list = True
            if op.path in FEATURE_LINK_PATHS or op.path == 'release_scope.features.included_in_release':
                proposal._semantic_binding = True
            old = before.cells.get(Target(path=op.path, item=op.item).key())
            total = r'^(?:전체\s*)?출시\s*(?:포함|대상)\s*기능\s*\d+\s*개\s*(?:와|과|및)\s*완료\s*기준\s*\d+\s*개'
            if (op.path == 'release_plan.milestones.completion_criteria' and op.action == 'replace'
                    and old and isinstance(old.value, str) and isinstance(op.value, str)
                    and re.match(total, old.value)):
                from core.planning_logic import replace_text_fragment
                proposed = replace_text_fragment(old.value, op.previous_text, op.value) if op.previous_text else op.value
                if re.sub(r'\d+', '#', proposed) == re.sub(r'\d+', '#', old.value):
                    derived_counts.append((op, proposed))
                    continue
            operations.append(proposal)
        apply_batch(candidate, processor.template, operations, source, start, end)
        if candidate.reviews:
            return None, ['turn_application:' + issue for issue in candidate.reviews[:10]]
        from updates.release_dependencies import reconcile_feature_exclusions, reconcile_release_feature_count
        reconcile_feature_exclusions(before,candidate,plan,source,start,end,trace)
        reconcile_release_feature_count(before,candidate,plan,source,start,end,trace)
        for op, proposed in derived_counts:
            current = candidate.state.cells.get(Target(path=op.path, item=op.item).key())
            if current is None or current.value != proposed:
                return None, ['derived_release_count_mismatch']
        from core.data_requirement_read import reconcile_named_conditions
        reconcile_named_conditions(before, candidate, source, start, end, trace)
        for qid, decision in decisions.items():
            if decision.status == 'answered' and any(q.id==qid for q in candidate.state.questions):
                return None, ['answered_question_change_not_applied:'+qid]
        if plan.clarification_target is not None and not plan.clarification:
            return None, ['clarification_target_requires_text']
        if plan.clarification and (not before.questions or plan.clarification_target is not None):
            target = plan.clarification_target
            if target is not None:
                if not _valid_question_target(processor, candidate.state, target):
                    return None, ['invalid_clarification_target']
            if not any(((q.target or q.answer_hint) == target
                         and q.text.strip() == plan.clarification.strip())
                       for q in candidate.state.questions):
                qid = f'Q{candidate.state.next_question:04d}'
                candidate.state.next_question += 1
                candidate.state.questions.insert(0,Question(id=qid,kind='clarify',answer_hint=target,
                    text=plan.clarification,evidence=source_evidence(source,start,end,[source.text[start:end]])))
                for existing in candidate.state.questions[1:]:
                    old_priority = candidate.state.question_priorities.get(existing.id,65)
                    candidate.state.question_priorities[existing.id] = min(old_priority,99)
                candidate.state.question_priorities[qid] = 100
        for qid, decision in decisions.items():
            q = bound_questions[qid]
            token = question_key(q)
            if decision.status in ('answered', 'deferred', 'cancelled'):
                candidate.state.questions = [old for old in candidate.state.questions if old.id != qid]
            if decision.status == 'answered':
                candidate.state.deferred_questions = [old for old in candidate.state.deferred_questions if old.id != qid]
                candidate.state.deferred_required = [value for value in candidate.state.deferred_required if value != token]
                if token and token not in candidate.state.resolved_required:
                    candidate.state.resolved_required.append(token)
            elif decision.status == 'deferred':
                candidate.state.resolved_required = [value for value in candidate.state.resolved_required if value != token]
                if not any(old.id == qid for old in candidate.state.deferred_questions):
                    candidate.state.deferred_questions.append(q.model_copy(deep=True))
                if token and token not in candidate.state.deferred_required:
                    candidate.state.deferred_required.append(token)
            elif decision.status == 'cancelled':
                from questions.required_check import KEYS, requirement_sufficient
                if token and token.split(':',1)[0] in KEYS and not requirement_sufficient(processor.template.export(candidate.state),token):
                    return None, ['cannot_cancel_missing_required_field']
                candidate.state.deferred_questions = [old for old in candidate.state.deferred_questions if old.id != qid]
                candidate.state.deferred_required = [value for value in candidate.state.deferred_required if value != token]
            elif not any(old.id == qid for old in candidate.state.questions):
                candidate.state.questions.append(q.model_copy(deep=True))
                candidate.state.resolved_required = [value for value in candidate.state.resolved_required if value != token]
            record_required(candidate.state, q, decision.status, source.text)
        requests = {request.id:request for request in candidate.state.input_requests if request.status == 'pending'}
        decisions_seen = set()
        for decision in plan.request_decisions:
            if (decision.request_id not in requests or decision.request_id in decisions_seen
                    or not decision.reason.strip()):
                return None, ['invalid_pending_input_decision']
            request = requests[decision.request_id]
            request.status,request.resolved_by = decision.status,source.text
            decisions_seen.add(decision.request_id)
        from core.planning_schema import TechnologyDecisionRecord
        from core.technology_policy import ROLE_LABELS
        tech_areas=[d.area for d in plan.technology_decisions]
        if len(tech_areas)!=len(set(tech_areas)) or set(tech_areas)-set(ROLE_LABELS):
            return None, ['invalid_technology_decision_areas']
        for decision in plan.technology_decisions:
            if not decision.quotes or any(not q.strip() or q not in source.text[start:end] for q in decision.quotes):
                return None, ['technology_decision_source_missing']
            candidate.state.technology_decisions[decision.area]=TechnologyDecisionRecord(
                area=decision.area,status=decision.status,
                evidence=source_evidence(source,start,end,decision.quotes))
        ensure_public_ids(candidate.state)
        try:
            validate_candidate_transition(processor.template, before, candidate.state, source, start, end)
        except ValueError as exc:
            return None, ['turn_transition:' + str(exc)]
        return candidate, []

# 입력을 모델로 해석하고 검증된 변경안만 원자적으로 적용한다.
def process_turn(processor, original, text, source_name=None, *, trace=None, budget=None, request_plan_verified=False):
    from storage.file_reader import windows

    if budget is None:
        budget = RecoveryBudget()
    if source_name is None and re.match(r'^\s*/resume\b', text, re.I):
        return resume_required(processor, original, text)
    from core.read_queries import query_spec, read_message
    if source_name is None and not request_plan_verified and query_spec(text):
        message, _ = read_message(processor.template, original, text)
        return TurnResult(state=original.model_copy(deep=True), updates=[message], conversation_only=True)
    source = Source(text=text.strip(), name=source_name, allow_question_reply=False)
    explicit_edit = is_explicit_edit(source.text)
    if source_name and source.digest in original.documents:
        return TurnResult(state=original.model_copy(deep=True), replay=True)
    if processor.plan_turn is None:
        return TurnResult(state=original.model_copy(deep=True), reviews=['자연어 변경·답변을 검토할 모델이 연결되지 않았어.'])
    result = TurnResult(state=original.model_copy(deep=True))
    all_windows_reviewed = True
    all_requests_verified = True
    from extraction.completion_coverage import CompletionAuditor
    completion_auditor = CompletionAuditor(processor.model, trace=trace, budget=budget)
    known = {q.id: q for q in [*original.questions, *original.deferred_questions]}
    for entry in reversed(original.required_answer_history):
        if entry.status not in ('cancelled','superseded') and latest_required(original,entry.token) == entry:
            known.setdefault(entry.question.id, entry.question)
    for start, end in windows(source.text):
        before = result.state.model_copy(deep=True)
        payload = {'source_text':source.text[start:end], 'source_name':source_name,
                   'source_segments':review_segments(source.text[start:end]),
                   'previous_context':source.text[max(0, start-800):start],
                   'requirements':processor.template.export(before), 'fields':processor.fields,
                   'identities':{key:value for key,value in IDENTITIES.items()
                                 if key in processor.template.rows},
                   'input_intent':'edit' if explicit_edit else ('requirements' if request_plan_verified else None),
                   **context(before),
                   'question_history':[entry.model_dump(mode='json') for entry in before.required_answer_history],
                   'pending_proposal': next((batch.model_dump(mode='json') for batch in reversed(before.advisory_batches) if batch.status == 'pending'), None),
                   'pending_inputs': [request.model_dump(mode='json') for request in before.input_requests if request.status == 'pending'],
                   'deferred_questions':[q.model_dump(mode='json') for q in before.deferred_questions],
                   'technology_decisions_before':{k:v.model_dump(mode='json') for k,v in before.technology_decisions.items()}}
        active_reply = active_reply_context(before, source.text[start:end]) if not source_name else None
        if active_reply:
            payload['questions'] = [q for q in payload['questions'] if q['id'] == active_reply]
            payload['answer_binding'] = {
                'question_id': active_reply,
                'mode': 'active_single_question',
                'instruction': '이 입력을 질문에 대한 답으로 해석할 때는 이 ID만 사용한다. '
                               '다른 질문을 추정하지 않는다. 별도 요구사항이면 질문을 완료하지 않는다.',
            }
        elif before.questions:
            payload['answer_binding'] = {
                'question_id': before.questions[0].id,
                'mode': 'context_only',
                'instruction': '현재 화면 질문의 맥락이다. 명시적으로 다른 질문에 답하거나 독립 편집한 경우는 해당 의도를 유지한다.',
            }
        if trace:
            trace('turn_context',{'source_text':source.text[start:end],
                'source_digest':source.digest,'requirements_before':payload['requirements'],
                'questions_before':payload['questions']})
        window = _TurnWindow(
            processor=processor, original=original, before=before, source=source,
            start=start, end=end, payload=payload, known=known, active_reply=active_reply,
            explicit_edit=explicit_edit, request_plan_verified=request_plan_verified,
            completion_auditor=completion_auditor, trace=trace, budget=budget,
        )
        try:
            plan = run_model_stage(processor.plan_turn, payload, TurnPlan, 'interpret_turn',
                                   trace=trace, budget=budget, check=window.check)
        except Exception as exc:
            kind = getattr(exc, 'kind', type(exc).__name__)
            issues = getattr(exc, 'issues', ())
            if trace:
                trace('turn_rejected', {'kind':kind,
                                        'failed_stage':getattr(exc,'failed_stage','interpret_turn'),
                                        'issues':list(issues), 'error':str(exc)})
            if kind == GPT_USAGE_BUDGET_EXHAUSTED:
                return TurnResult(state=original.model_copy(deep=True), input_rejected=True,
                                  usage_limit=next(iter(issues), 'estimated_token_limit'),
                                  reviews=['현재 실행의 GPT 한도로 요청 처리가 보류됐어.'])
            return TurnResult(state=original.model_copy(deep=True), input_rejected=True, reviews=['입력의 의미·대상·변경 범위를 검증하지 못했어. 기존 데이터와 질문을 유지했어.'])
        plan = window.accepted_plan or plan
        trial = window.trial
        if trial.conversation_only:
            return trial
        result.state = trial.state
        all_windows_reviewed = all_windows_reviewed and trial.source_review_verified
        all_requests_verified = all_requests_verified and trial.request_verified
        result.reviewed_project = result.reviewed_project or trial.reviewed_project
        result.saved += trial.saved + bool(plan.question_decisions) + bool(plan.request_decisions) + bool(plan.technology_decisions)
        result.updates.extend(trial.updates)
        if plan.clarification:
            result.reviews.append(plan.clarification)
            result.clarification_question_ids.extend(q.id for q in result.state.questions
                if q.text == plan.clarification
                and (q.target or q.answer_hint) == plan.clarification_target
                and q.id not in result.clarification_question_ids)
        if trace:
            trace('turn_applied', {'intent':plan.intent, 'operations':len(plan.operations),
                                   'applied_operations':[op.model_dump(mode='json') for op in plan.operations],
                                   'question_decisions':[d.model_dump() for d in plan.question_decisions]})
    result.source_review_verified = all_windows_reviewed and not result.reviews
    result.request_verified = all_requests_verified and not result.reviews
    if result.request_verified:
        from storage.request_state import resolve_retried_input
        resolve_retried_input(result.state,source.text)
    result.review_carries_forward = all_windows_reviewed and not result.reviews
    if source_name and result.source_review_verified:
        result.state.documents.append(source.digest)
    return result
