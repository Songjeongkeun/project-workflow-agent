# 모델 공급자와 무관한 요구사항 처리기를 정의한다.


from collections.abc import Callable
from contextlib import contextmanager
from hashlib import sha256
import json

from core.model_runtime import ModelError
from storage.file_reader import windows

from core.planning_logic import (
    DATA_FIELDS, EXCEPTIONS, FEATURE_BEHAVIOR, Rejected, Source, TurnResult, apply_batch,
    apply_source_review, canonical_operation, context, locate, preview_batch,
    review_feature_labels, review_record_refs, review_segments, coverage_issues,
    data_review_inventory, data_review_issues,
)
from core.planning_schema import (
    Proposal, FEATURE_LINK_PATHS, Target, AdvisoryDraft, AdvisoryResponse, CompletionReview,
    Extraction, ProjectState, SourceReview, Template, IDENTITIES, LABELS, TurnPlan, TurnReview, TurnRepair, PlatformAssessment,
    compact, ensure_public_ids, validate_public_ids, SYSTEM_OWNED_PATHS, row_matches, validate_state,
)
from questions.required_check import RequiredAssessment, QuestionSemanticReview
from extraction.field_audit import field_review_inventory, field_review_issues, assess_platform, platform_consistency
from updates.answer_flow import AnswerInterpretation
from questions.decision_flow import BoundDecisionAnswer, BoundDecisionReview


from providers.common.extractor import CommonExtractor
from providers.common.prompts import (classification_prompt, review_retry_prompt, field_review_prompt, coverage_prompt, system_prompt)
from providers.factory import create_extractor



# 입력 추출·변경·검토에 쓰는 모델과 템플릿 및 공통 처리 흐름을 연결한다.
class PlanningProcessor:
    # 설정에 맞는 모델 실행기를 생성한다.
    def _create_extractor(self, provider):
        return create_extractor(provider)

    # 현재 실행기가 등록 TXT의 파서 기반 최초 분석을 사용하는지 확인한다.
    @property
    def uses_parser_initial(self):
        return (self.use_structured_initial and isinstance(self.model, CommonExtractor)
                and callable(getattr(self.model, 'unified_review', None))
                and callable(getattr(self.model, 'unified_correct', None)))

    # 요구사항 템플릿과 모델 실행기를 초기화한다.
    def __init__(self, template: Template, extract: Callable[[dict], Extraction] | None = None,
                 *, review: Callable[[dict], SourceReview] | None = None,
                 assess: Callable[[dict], RequiredAssessment] | None = None,
                 answer: Callable[[dict], AnswerInterpretation] | None = None,
                 repair: Callable[[dict], SourceReview] | None = None,
                 suggest: Callable[[dict], AdvisoryDraft | AdvisoryResponse] | None = None,
                 review_completion: Callable[[dict], CompletionReview] | None = None,
                 decide: Callable[[dict], BoundDecisionAnswer] | None = None,
                 review_decision: Callable[[dict], BoundDecisionReview] | None = None,
                 plan_turn: Callable[[dict], TurnPlan] | None = None,
                 review_turn: Callable[[dict], TurnReview] | None = None,
                 review_questions: Callable[[dict], QuestionSemanticReview] | None = None,
                 review_platform: Callable[[dict], PlatformAssessment] | None = None,
                 require_semantic_audits: bool | None = None,
                 require_quality_audits: bool | None = None,
                 plan_request=None, review_request=None, provider: str | None = None):
        self.plan_request=plan_request
        self.review_request=review_request
        self.template = template
        self.use_structured_initial = True
        self.use_simple_questions = (extract is None and assess is None and review_questions is None
                                     and not require_quality_audits)
        self.review_platform = review_platform
        self.plan_turn = plan_turn
        self.review_turn = review_turn
        self.repair_turn = None
        self.align_question_target = None
        self._enable_turn_repair = plan_turn is None and review_turn is None
        if any(callback is not None for callback in (answer, decide, review_decision)):
            raise ValueError('사용자 정의 답변은 plan_turn과 review_turn을 사용해 줘. 이전 answer/decide/review_decision 콜백은 지원하지 않아.')
        if extract is None:
            self.model = self._create_extractor(provider)
            self.plan_request=plan_request or self.model.plan_request
            self.review_request=review_request or self.model.review_request
            self.model._full_receipts = bool(require_quality_audits)
            self.review_platform = review_platform or (self.model.review_platform if require_quality_audits else None)
            self.plan_turn = plan_turn or self.model.plan_turn
            self.review_turn = review_turn or self.model.review_turn
            self.repair_turn = self.model.repair_turn if self._enable_turn_repair else None
            self.align_question_target = self.model.align_question_target if self._enable_turn_repair else None
            self.review = review if review is not None else self.model.review
            self.assess = assess if assess is not None else self.model.assess
            self.repair = repair if repair is not None else self.model.repair
            self.suggest = suggest if suggest is not None else self.model.suggest
            self.review_completion = review_completion if review_completion is not None else self.model.review_completion
            self.review_questions = review_questions if review_questions is not None else self.model.review_questions
        else:
            self.model = extract
            self.plan_turn = plan_turn or self.interpret_operations
            self.review_turn = review_turn or (self.review_operations if review is not None else None)
            self.review = review
            self.assess = assess
            self.repair = repair
            self.suggest = suggest
            self.review_completion = review_completion
            self.review_questions = review_questions
        
        
        if self.plan_request is None and callable(getattr(type(self.model),'plan_request',None)):
            self.plan_request=self.model.plan_request
        if self.review_request is None and callable(getattr(type(self.model),'review_request',None)):
            self.review_request=self.model.review_request
        self._semantic_audits = bool(require_semantic_audits) or bool(require_quality_audits)
        self._quality_audits = bool(require_quality_audits)
        if isinstance(self.model,CommonExtractor) and require_semantic_audits is False:
            raise ValueError('기본 운영 모델의 의미 검토 계약은 해제할 수 없어.')
        if isinstance(self.model,CommonExtractor) and require_quality_audits is False:
            raise ValueError('기본 운영 모델의 필드·질문 검토 계약은 해제할 수 없어.')
        self.fields = {path: {'type': kind, 'label': LABELS[path]}
                       for path, kind in template.fields.items() if path not in SYSTEM_OWNED_PATHS}

    # 현재 처리기가 필수 의미 검토를 요구하는지 확인한다.
    @property
    def require_semantic_audits(self):
        return self._semantic_audits or isinstance(self.model,CommonExtractor)

    # 현재 처리기가 품질 검토를 요구하는지 확인한다.
    @property
    def require_quality_audits(self):
        return self._quality_audits or isinstance(self.model,CommonExtractor)

    # 검토 결과에 상세한 읽기 증명이 필요한지 확인한다.
    @property
    def require_detailed_receipts(self):
        return self._quality_audits

    # 데이터 항목별 검토 증명이 필요한지 확인한다.
    @property
    def require_data_receipts(self):
        return self._semantic_audits

    # 기존 추출 콜백 응답을 공통 변경안 형식으로 변환한다.
    def interpret_operations(self, payload):
        import re
        from core.planning_schema import TurnOperation, TurnQuestionDecision
        incoming = self.model({**payload, 'input_kind':'document' if payload.get('source_name') else 'message',
                               'input_intent':payload.get('input_intent'), 'task':'edit'})
        if isinstance(incoming, TurnPlan):
            return incoming
        if not isinstance(incoming, Extraction):
            raise ModelError('추출 콜백의 응답 형식을 확인해 줘.', kind='response_schema')
        questions = {q['id']:q for q in payload.get('questions', [])}
        addressed = re.match(r'^\s*(Q\d{4,})\s*[:：]', payload['source_text'], re.I)
        operations = []
        decisions = {}
        clarification = None
        clarification_target = None
        for op in incoming.operations:
            op = canonical_operation(op,self.template)
            if op.action in ('question', 'clarify'):
                clarification = op.question
                if op.path in self.fields:
                    from core.planning_schema import Target
                    clarification_target = Target(path=op.path,item=op.item)
                continue
            reply_to = op.reply_to
            if op.action == 'answer' and reply_to is None and addressed:
                reply_to = addressed[1].upper()
            if op.action == 'answer' and reply_to is None and len(questions) == 1:
                reply_to = next(iter(questions))
            target = questions.get(reply_to, {}).get('target') or questions.get(reply_to, {}).get('answer_hint')
            if target is None and op.path is None and op.action in ('replace','clear'):
                target = payload.get('focus')
            path = op.path or (target['path'] if target else None)
            item = op.item if op.item is not None else target.get('item') if target else None
            if path not in self.fields:
                raise ModelError('추출 콜백의 대상이 올바르지 않아.', kind='candidate_validation')
            kind = self.fields[path]['type']
            value = op.value
            if op.choice is not None:
                options = questions.get(reply_to, {}).get('options', [])
                if not 1 <= op.choice <= len(options) or value is not None:
                    raise ModelError('선택한 질문의 보기 번호가 올바르지 않아.', kind='candidate_validation')
                value = options[op.choice - 1]
            if value is None and op.action not in ('clear', 'remove_item'):
                value = '\n'.join(op.quotes) if kind == 'text' else op.quotes if kind == 'list' else None
            operations.append(TurnOperation(action=op.action, path=path, item=item, value=value,
                                            quotes=op.quotes, reply_to=reply_to, previous_text=op.previous_text, evidence_refs=op.evidence_refs))
            if reply_to:
                decisions[reply_to] = TurnQuestionDecision(question_id=reply_to, status='answered')
        intent = 'answer' if decisions else 'clarify' if clarification and not operations else 'requirements'
        return TurnPlan(intent=intent, operations=operations, question_decisions=list(decisions.values()),
                        clarification=clarification,clarification_target=clarification_target)

    # 기존 검토 콜백 응답을 공통 의미 검토 형식으로 변환한다.
    def review_operations(self, payload):
        response = self.review({**payload, 'task_kind':'edit', 'candidate_json':payload['candidate_requirements'],
                                'source_segments':review_segments(payload['source_text']),
                                'draft':[{'operation_index':index, **op} for index, op in enumerate(payload['plan']['operations'])]})
        if isinstance(response, TurnReview):
            return response
        if not isinstance(response, SourceReview):
            raise ModelError('검토 콜백의 응답 형식을 확인해 줘.', kind='response_schema')
        issues = list(response.issues)
        if response.corrections or response.feature_changes or response.exceptions:
            issues.append('검토 콜백의 보완 요구를 반영한 전체 변경안을 다시 생성해 줘.')
        return TurnReview(valid=not issues, issues=issues, reviewed_targets=payload['required_review_targets'],
                          coverage=response.coverage,data_reviews=response.data_reviews,field_reviews=response.field_reviews)

    # 모델 실행기에 연결된 진단 수집 정보를 반환한다.
    @contextmanager
    def model_diagnostics(self, trace):
        # CLI 관리형 그래프와 일반 실행 모두 동일한 진단 연결을 사용한다.
        if not isinstance(self.model, CommonExtractor):
            yield
            return
        previous = getattr(self.model, '_usage_trace', None)
        self.model._usage_trace = trace
        try:
            yield
        finally:
            self.model._usage_trace = previous

    # LangGraph로 프로젝트 입력을 처리한다.
    def run(self, state: ProjectState, text: str, source_name: str | None = None,
            *, trace: Callable[[str, dict], None] | None = None) -> TurnResult:
        from planning_graph import invoke_planning_graph
        with self.model_diagnostics(trace):
            return invoke_planning_graph(self, state, text, source_name, trace=trace)

    # 실패한 관련 기능 연결만 검증 후 복구한다.
    def recover_review_links(self, result: TurnResult, text: str, *, source_name=None, trace=None, feedback=None) -> bool:
        if not result.retry_links or self.repair is None:
            return False
        from core.planning_logic import apply_feature_links, source_evidence
        from core.planning_schema import validate_transition, identity
        previous = result.state
        source = Source(text=text.strip(), name=source_name)
        before = self.template.export(previous)
        permitted = {}
        ready = []
        resolved_issues = []
        for issue in result.retry_links:
            start = issue.get('window_start', 0)
            end = issue.get('window_end', len(source.text))
            if not 0 <= start <= end <= len(source.text):
                continue
            segments = review_segments(source.text[start:end])
            addressed = []
            targets = set()
            for record in issue['records']:
                path = record['path']
                if path not in FEATURE_LINK_PATHS:
                    continue
                row_path = path.rpartition('.')[0]
                quotes = list(record.get('quotes') or [])
                refs = record.get('source_refs') or []
                if any(not 0 <= index < len(segments) for index in refs):
                    continue
                quotes = quotes or [segments[index] for index in refs]
                try:
                    proofs = source_evidence(source, start, end, quotes)
                except Rejected:
                    continue
                if not proofs:
                    continue
                matches = row_matches(previous, row_path, record.get('item') or '')
                if not matches:
                    matches = {rid for rid, row in previous.rows.items() if row.path == row_path
                               and any(identity(row.label) in identity(proof.quote) for proof in proofs)}
                if len(matches) != 1:
                    continue
                rid, = matches
                key = Target(path=path, item=rid).key()
                permitted.setdefault(key, []).append(proofs)
                targets.add(key)
                addressed.append({**record, 'item': rid, 'quotes': quotes, 'source_refs': []})
            if addressed:
                ready.append({**issue, 'records': addressed})
            if addressed and len(addressed) == len(issue['records']):
                resolved_issues.append((issue, targets))
        if not permitted:
            return False
        allowed_rows = {key.partition('@')[2] for key in permitted}
        allowed = [{'id': previous.public_ids.get(row_id, row_id),
                    'internal_id': row_id, 'label': row.label, 'type': row.path}
                   for row_id, row in previous.rows.items()
                   if row_id in allowed_rows or row.path == 'release_scope.features']
        payload = {'task_kind':'repair_links','source_text':source.text,
                   'failed_links':ready,
                   'allowed_targets':allowed,
                   'requirements':before,
                   'fields': {path: self.fields[path] for path in FEATURE_LINK_PATHS
                              if path in self.fields and any(key.startswith(path+'@') for key in permitted)}}
        if feedback:
            payload['recovery_feedback'] = feedback
        from core.model_runtime import validated_model_response
        answer = validated_model_response(self.repair(payload), SourceReview)
        candidates = [r for c in answer.corrections for r in c.records]
        if trace:
            trace('review_recovery_response', {'records': [
                r.model_dump(include={'path', 'item', 'value'}) for r in candidates
            ]})
        if not answer.corrections and not answer.feature_changes and not answer.exceptions:
            return False
        if answer.feature_changes or answer.exceptions or any(c.operation_indices for c in answer.corrections):
            raise ModelError('관련 기능 외 복구 작업은 허용하지 않아', kind='candidate_validation')
        if not candidates or len(candidates) > len(permitted):
            raise ModelError('실패한 연결만 한 번씩 복구해 줘', kind='candidate_validation')

        # 거부한 연결의 대상과 이유를 다음 시도에 전달한다.
        def invalid(record, reason):
            detail = f'path={record.path} item={record.item!r} features={record.value!r} · {reason}'
            return ModelError(reason, kind='candidate_validation', issues=[detail])

        trial = TurnResult(state=previous.model_copy(deep=True))
        seen = set()
        for record in candidates:
            if record.path not in FEATURE_LINK_PATHS:
                raise invalid(record, '복구 범위 외 필드를 수정하려 했어')
            row_path = record.path.rpartition('.')[0]
            matches = row_matches(previous, row_path, record.item or '')
            if len(matches)!=1:
                raise invalid(record, '복구 대상 ID가 없거나 여러 항목을 가리켜')
            rid, = matches
            key = Target(path=record.path,item=rid).key()
            if key not in permitted or key in seen:
                raise invalid(record, '실패했던 항목의 범위를 벗어난 복구 요청이야')
            seen.add(key)
            if record.source_refs:
                raise invalid(record, '복구 응답은 직접 원문 인용만 허용해')
            try:
                proofs = source_evidence(source, 0, len(source.text), record.quotes)
            except Rejected as exc:
                raise invalid(record, str(exc)) from exc
            if not proofs or any(not any(p.start < old.end and old.start < p.end for p in proofs for old in group)
                                 for group in permitted[key]):
                raise invalid(record, '기존 실패 근거와 무관한 복구 요청이야')
            if not isinstance(record.value, list) or not record.value:
                raise invalid(record, '복구할 기능 ID가 비어 있어')
            refs=[]
            for ref in record.value:
                found = {previous.public_ids[i] for i in row_matches(previous, 'release_scope.features', ref)}
                if len(found)!=1:
                    raise invalid(record, '복구 기능 참조가 유효하지 않아')
                refs.append(next(iter(found)))
            operation = Proposal(action='record', path=record.path, item=rid, value=refs, quotes=record.quotes)
            apply_feature_links(trial, [operation], {}, source, 0, len(source.text), queue_repair=True)
            if trial.reviews:
                reason = trial.reviews[-1]
                if trial.retry_links:
                    gap = trial.retry_links[-1]
                    reason += f" · 기능 근거 누락={list(gap['feature_evidence'])}, 대상 근거 누락={gap['missing_target_evidence']}"
                raise invalid(record, reason)
        if not trial.saved:
            raise ModelError('복구 응답에 반영할 연결 변경이 없어', kind='candidate_validation')
        changed = {key for key in set(previous.cells) | set(trial.state.cells)
                   if previous.cells.get(key) != trial.state.cells.get(key)}
        if (not changed.issubset(permitted)
                or previous.model_dump(exclude={'cells'}) != trial.state.model_dump(exclude={'cells'})):
            raise ModelError('복구안이 실패한 연결 외 데이터를 변경했어', kind='candidate_validation')
        validate_transition(self.template, previous, trial.state, source.text)
        result.state=trial.state
        result.saved+=trial.saved

        for issue, targets in resolved_issues:
            if not targets.issubset(seen):
                continue
            result.retry_links.remove(issue)
            if issue['error'] in result.reviews and not any(
                pending['error'] == issue['error'] for pending in result.retry_links
            ):
                result.reviews.remove(issue['error'])
        if trace:trace('review_recovery_applied',{'count':len(seen)})
        return True

    # 원문 추출부터 검증 및 상태 반영까지 실행한다.
    def run_core(self, state: ProjectState, text: str, source_name: str | None = None,
                 *, trace: Callable[[str, dict], None] | None = None, budget=None, explicit_edit: bool = False,source_cache=None,
                 initial_analysis=False) -> TurnResult:
        from core.model_runtime import run_model_stage, MAX_STAGE_ATTEMPTS
        text = text.strip()
        if not text or '\x00' in text:
            raise ValueError('읽을 수 있는 입력 텍스트가 없어.')
        source = Source(text=text, name=source_name, allow_question_reply=not explicit_edit)
        cache=source_cache if source_cache is not None else {}
        # 진단 모드가 켜진 경우에만 이벤트를 기록한다.
        def emit(stage: str, make_data: Callable[[], dict]):
            if trace is not None:
                trace(stage, make_data())
        if initial_analysis and (state.initial_input_status != 'accepted' or state.initial_analysis_status != 'pending'
                                 or not source_name or explicit_edit):
            raise ValueError('최초 분석은 접수된 TXT에 대해서만 실행할 수 있어.')
        structured_path = (self.use_structured_initial and isinstance(self.model, CommonExtractor) and not explicit_edit
                           and (initial_analysis or (not state.cells and not state.rows and not state.questions
                           and not state.required_answer_history and not state.changes)))
        # 등록된 TXT만 파서로 분석하고 검토 실패 시 기존 추출 방식으로 돌아가지 않는다.
        parser_path = initial_analysis and self.uses_parser_initial
        from core.object_contract import initial_extract_prompt
        if parser_path:
            from extraction.unified_validation import REVIEW_PROMPT as OBJECT_REVIEW
            extraction_prompt = ''  # 파이썬 파서는 추출 프롬프트를 사용하지 않는다.
        else:
            from extraction.semantic_reviewer import REVIEW_PROMPT as OBJECT_REVIEW
            extraction_prompt = initial_extract_prompt(text) if structured_path else CommonExtractor().extract()
        emit('input', lambda: {
            'source_name': source_name, 'source_digest': source.digest,
            'source_length': len(text),
            'initial_analysis':bool(initial_analysis),
            'provider': self.model.provider_name if isinstance(self.model, CommonExtractor) else 'custom_callback',
            'model': self.model.runtime.settings.model if isinstance(self.model, CommonExtractor) else 'custom_callback',
            'review_model': self.model.runtime.settings.review_model if isinstance(self.model, CommonExtractor) else None,
            'extraction_mode': 'python_parser_unified' if parser_path else 'existing_llm_extraction',
            'extraction_prompt_sha256': None if parser_path else sha256(extraction_prompt.encode('utf-8')).hexdigest(),
            'review_prompt_sha256': sha256((OBJECT_REVIEW if structured_path or parser_path else CommonExtractor().review_source()).encode('utf-8')).hexdigest(),
            'system_prompt_sha256': sha256(system_prompt().encode('utf-8')).hexdigest(),
            'edit_prompt_sha256': sha256(CommonExtractor().edit().encode('utf-8')).hexdigest(),
            'edit_review_prompt_sha256': sha256(CommonExtractor().review_edit().encode('utf-8')).hexdigest(),
        })


        if parser_path:
            from extraction.unified_initial import ingest_parsed_initial
            return ingest_parsed_initial(self, state, text, source_name, trace=trace, budget=budget)

        if structured_path:
            from extraction.structured_initial import ingest_initial
            return ingest_initial(self,state,text,source_name,trace=trace,budget=budget)

        project = state.model_copy(deep=True)
        ensure_public_ids(project)
        validate_state(self.template, project)
        replay = bool(source.name and source.digest in project.documents)
        emit('initial_state', lambda: {'state': project.model_dump(mode='json'), 'replay': replay})
        result = TurnResult(state=project, replay=replay)
        source_windows = [] if replay else list(windows(source.text))
        reviewed_windows = 0

        for start, end in source_windows:
            cache_key=(source.digest,start,end,sha256(json.dumps(
                result.state.model_dump(mode='json'),sort_keys=True,ensure_ascii=False).encode()).hexdigest())
            cached=cache.setdefault(cache_key,{})
            retry_start = len(result.retry_links)
            payload = {
                'source_text': source.text[start:end],
                'input_kind': 'document' if source.name else 'message',
                'source_name': source.name,
                'previous_context': source.text[max(0, start - 800):start],
                'fields': self.fields,
                'identities': {key: value for key, value in IDENTITIES.items() if key in self.template.rows},
                'public_feature_ids': {item: result.state.public_ids[item]
                                       for item, row in result.state.rows.items()
                                       if row.path == 'release_scope.features'},
                **context(result.state),
            }
            if explicit_edit:
                payload['input_intent'] = 'edit'
                payload['active_question'] = None
            task = 'edit' if not source_name and (payload['existing']['rows'] or payload['existing']['fields'] or payload['questions'] or explicit_edit) else 'extract'

            # 추출 응답의 명백한 경로·대상·근거 오류를 검사한다.
            def check_extraction(candidate):
                issues = []
                invalid_quotes = []
                for index, op in enumerate(candidate.operations):
                    if op.path is not None and canonical_operation(op, self.template).path not in self.fields:
                        issues.append(f'operation[{index}]:invalid_field')
                    if explicit_edit and (op.action == 'answer' or op.reply_to is not None):
                        issues.append(f'operation[{index}]:reply_not_allowed')
                    if op.reply_to in result.state.dynamic_question_reasons:
                        issues.append(f'operation[{index}]:bound_decision_requires_answer_route')
                    if op.reply_to is not None and not any(q.id == op.reply_to for q in result.state.questions):
                        issues.append(f'operation[{index}]:unknown_question')
                    if op.action not in ('question', 'clarify') and any(locate(payload['source_text'], q.strip()) is None for q in op.quotes):
                        invalid_quotes.append(f'operation[{index}]:invalid_quote')
                if task == 'edit' or (self.review is None and len(invalid_quotes) == len(candidate.operations)):
                    issues.extend(invalid_quotes)
                if task == 'edit' and not issues and candidate.operations:
                    trial = preview_batch(result.state, self.template, candidate.operations, source, start, end)
                    if any(any(marker in warning for marker in ('존재하지 않거나 종류가 다른 ID', '사용자가 지정한 ID의 범위를 벗어났어', '원문에 지정된 ID와 수정 대상이 일치하지 않아', '사용자가 지정한 항목의 범위를 벗어났어', '원문에 명시된 기능 ID와 연결 대상이 일치하지 않아', '질문과 답변의 저장 대상 확인 필요')) for warning in trial.reviews):
                        issues.append('edit_target_guard')
                return issues

            try:
                if 'extraction' in cached:
                    extraction=cached['extraction'].model_copy(deep=True)
                    emit('source_cache_reused',lambda:{'stage':'extraction','window_start':start})
                else:
                    extraction = run_model_stage(self.model, payload, Extraction, task, trace=trace, budget=budget,
                                                 check=check_extraction, preserve_rejected=not explicit_edit)
                    cached['extraction']=extraction.model_copy(deep=True)
            except Exception as exc:
                emit('extraction_error', lambda: {'error_type': type(exc).__name__, 'message': str(exc)})
                raise
            operations = [op.model_copy(deep=True) for op in cached.get('operations',extraction.operations)]
            emit('extraction', lambda: {'window_start': start, 'window_end': end,
                                'response': extraction.model_dump(mode='json')})
            if self.review is not None:
                window = payload['source_text']
                relevant = [
                    {'operation_index': index, **op.model_dump(include={'action', 'path', 'item', 'value', 'quotes'}),
                     'invalid_quotes': [quote for quote in op.quotes if locate(window, quote.strip()) is None]}
                    for index, op in enumerate(operations)
                    if op.action in ('record', 'extend') and op.reply_to is None
                ]
                if not (not source.name and ((result.state.questions and not explicit_edit) or (operations and not relevant))):
                    baseline = preview_batch(result.state, self.template, operations, source, start, end)
                    emit('preview', lambda: {'window_start': start, 'window_end': end,
                                     'candidate_json': self.template.export(baseline.state),
                                     'warnings': list(baseline.reviews)})
                    labels = review_feature_labels(result.state, operations, payload['source_text'],
                                                   baseline.state)
                    segments = review_segments(window)
                    if 'platform' not in cached:cached['platform']=assess_platform(self,window,result.state,budget,trace)
                    platform_verdict=cached['platform']
                    review_payload = {
                            'source_environment':platform_verdict.model_dump(mode='json') if platform_verdict else None,
                            'task_kind': task,
                            'prior_recovery_issues':cached.get('issues',[]),
                            'source_text': payload['source_text'],
                            'source_segments': segments,
                            'source_segment_ids': list(range(len(segments))),
                            'previous_context': payload['previous_context'],
                            'fields': self.fields,
                            'identities': payload['identities'],
                            'public_feature_ids': payload['public_feature_ids'],
                            'existing': payload['existing'],
                            'evidence_catalog': payload['evidence_catalog'],
                            'approved_proposals': payload['approved_proposals'],
                            'candidate_json': self.template.export(baseline.state),
                            'candidate_warnings': list(baseline.reviews),
                            'candidate_questions': context(baseline.state)['questions'],
                            'data_review_inventory': data_review_inventory(self.template,result.state,baseline.state,baseline.row_aliases),
                            'field_review_inventory':field_review_inventory(self.template,result.state,baseline.state,include_delivery=True),
                            'confirmed_fields': sorted({change.target.key() for change in result.state.changes}),
                            'feature_labels': labels,
                            'existing_feature_behavior': {
                                item: cell.value for item in labels
                                if (cell := result.state.cells.get(f'{FEATURE_BEHAVIOR}@{item}'))
                            },
                            'existing_exceptions': [row.label for row in result.state.rows.values()
                                                    if row.path == EXCEPTIONS],
                            'draft': relevant,
                    }
                    if task == 'extract':
                        candidate = review_payload['candidate_json']
                        review_payload['source_coverage_checks'] = {
                            'release_scope.supported_platforms': candidate['release_scope']['supported_platforms'],
                            'data_rules.error_and_integrity_handling': candidate['data_rules']['error_and_integrity_handling'],
                        }
                        draft_items = {row_id: key for (path, key), row_id in baseline.row_aliases.items()
                                       if path == DATA_FIELDS}
                        review_payload['unlinked_data_fields'] = []
                        for row_id, row in baseline.state.rows.items():
                            if row.path != DATA_FIELDS or (row_id not in draft_items and not locate(window, row.label)):
                                continue
                            link = baseline.state.cells.get(Target(path=f'{DATA_FIELDS}.related_features', item=row_id).key())
                            if link is None or not link.value:
                                item = row_id if row_id in result.state.rows else draft_items.get(row_id, row_id)
                                review_payload['unlinked_data_fields'].append({'item': item, 'name': row.label})
                    review_trial = None
                    review_rebased = False
                    review_calls = 0
                    quality_errors = []

                    # 복구된 후보 기준으로 검토를 호출하고 이전 응답을 잘못 재사용하지 않게 한다.
                    def invoke_review(arguments):
                        nonlocal review_calls
                        review_calls += 1
                        if review_rebased and 'recovery_feedback' in arguments:
                            arguments['recovery_feedback'].pop('previous_response',None)
                            arguments['recovery_feedback']['candidate_updated'] = True
                        return self.review(arguments)

                    # 재검토 응답의 기계적 오류와 명백한 적용 실패를 검사한다.
                    def check_review(candidate):
                        nonlocal review_trial, operations, baseline, labels, review_rebased, quality_errors
                        review_trial = None
                        quality_errors = []
                        semantic_issues = ['source_semantic:' + issue for issue in candidate.issues]
                        issues = []
                        quote_issues = []
                        for i, change in enumerate(candidate.feature_changes):
                            if change.operation_index is not None and not 0 <= change.operation_index < len(operations):
                                issues.append(f'feature_changes[{i}]:invalid_operation_index')
                        for i, correction in enumerate(candidate.corrections):
                            if any(not 0 <= index < len(operations) for index in correction.operation_indices):
                                issues.append(f'corrections[{i}]:invalid_operation_index')
                            for j, record in enumerate(correction.records):
                                if record.path not in self.fields:
                                    issues.append(f'corrections[{i}].records[{j}]:invalid_field')
                                try:
                                    review_record_refs(record, segments)
                                except Rejected:
                                    issues.append(f'corrections[{i}].records[{j}]:invalid_source_ref')
                                for k, quote in enumerate(record.quotes):
                                    if locate(window, quote.strip()) is None:
                                        excerpt = json.dumps(quote[:160], ensure_ascii=False)
                                        quote_issues.append(
                                            f'corrections[{i}].records[{j}].quotes[{k}]:invalid_quote '
                                            f'path={record.path} quote={excerpt}'
                                        )
                        if not issues:
                            trial = TurnResult(state=result.state.model_copy(deep=True))
                            reviewed = apply_source_review(trial, self.template, [op.model_copy(deep=True) for op in operations],
                                                candidate, labels, source, start, end, baseline,strict_review=self.require_quality_audits)
                            final_preview = preview_batch(result.state,self.template,reviewed,source,start,end,
                                                          capture_links=self.require_quality_audits)
                            application_clean = not trial.reviews and not final_preview.reviews
                            missing = coverage_issues(candidate,window,self.template,final_preview.state,
                                final_preview.row_aliases,required=self.require_semantic_audits)
                            missing.extend(data_review_issues(candidate,window,self.template,result.state,final_preview.state,
                                final_preview.row_aliases,required=self.require_data_receipts,
                                sparse=not self.require_data_receipts))
                            quality_errors=field_review_issues(candidate,window,self.template,result.state,baseline.state,final_preview.state,
                                final_preview.row_aliases,include_delivery=True,required=self.require_detailed_receipts,
                                sparse=not self.require_detailed_receipts)
                            quality_errors.extend(platform_consistency(platform_verdict,final_preview.state))
                            missing.extend(quality_errors)
                            issues.extend('source_coverage:'+message for message in missing)
                            if self.require_quality_audits:
                                issues.extend('source_application:'+message for message in final_preview.reviews)
                            trial.reviews.extend('원문 포괄 검토 미완료 · '+message for message in missing)
                            link_errors = {issue['error'] for issue in trial.retry_links}
                            markers = ('재검토 대상 확인 필요', '재검토 인용 확인 필요', '재검토할 초안 항목 확인 필요',
                                       '재검토할 원문 문장 번호 확인 필요', '재검토 필드 경로 확인 필요',
                                       '재검토 결과 형식 확인 필요', '재검토 원문 근거 누락',
                                       '재검토 결과의 수치 근거 확인 필요', '재검토 반영 실패', '원문 인용 확인 필요')
                            failures = ([item.detail for item in trial.validation_issues] if self.require_quality_audits else
                                list(dict.fromkeys(w for w in trial.reviews if w not in link_errors and any(m in w for m in markers))))
                            if failures or quote_issues:
                                issues.append('review_candidate_guard')
                                issues.extend(quote_issues[:10])
                                issues.extend('review_warning:' + w[:160] for w in failures[:10])
                            issues = semantic_issues + issues
                            review_trial = trial, reviewed, not issues
                            unresolved_links={item['error'] for item in final_preview.retry_links}
                            preview_staged=all(message in unresolved_links for message in final_preview.reviews)
                            if ((semantic_issues or self.require_quality_audits and issues) and (application_clean or self.require_quality_audits and preview_staged) and not quote_issues and reviewed != operations
                                    and review_calls < MAX_STAGE_ATTEMPTS and (budget is None or budget.remaining > 0)):
                                operations = reviewed
                                baseline = final_preview
                                labels = review_feature_labels(result.state,operations,window,baseline.state)
                                body = self.template.export(baseline.state)
                                review_payload.update(candidate_json=body,candidate_warnings=[],
                                    candidate_questions=context(baseline.state)['questions'],feature_labels=labels,
                                    data_review_inventory=data_review_inventory(self.template,result.state,baseline.state,baseline.row_aliases),
                                    field_review_inventory=field_review_inventory(self.template,result.state,baseline.state,include_delivery=True),
                                    existing_feature_behavior={item:cell.value for item in labels
                                        if (cell:=result.state.cells.get(f'{FEATURE_BEHAVIOR}@{item}'))},
                                    draft=[{'operation_index':i,**op.model_dump(include={'action','path','item','value','quotes'}),
                                            'invalid_quotes':[]} for i,op in enumerate(operations)
                                        if op.action in ('record','extend') and op.reply_to is None],
                                    candidate_revision=review_payload.get('candidate_revision',0)+1)
                                if task == 'extract':
                                    review_payload['source_coverage_checks'] = {
                                        'release_scope.supported_platforms':body['release_scope']['supported_platforms'],
                                        'data_rules.error_and_integrity_handling':body['data_rules']['error_and_integrity_handling']}
                                    review_payload['unlinked_data_fields'] = [
                                        {'item':row['item'],'name':row['name']} for row in review_payload['data_review_inventory']
                                        if not row['values'].get('related_features')]
                                review_rebased = True
                                cached['operations']=[op.model_copy(deep=True) for op in operations]
                                emit('source_review_rebased',lambda:{'candidate_revision':review_payload['candidate_revision'],
                                    'operation_count':len(operations),'persisted':False})
                        else:
                            issues = semantic_issues + issues
                            issues.extend(quote_issues[:10])
                        cached['issues']=issues
                        return issues

                    try:
                        checked = run_model_stage(invoke_review, review_payload, SourceReview, 'review_' + task,
                                                  trace=trace, budget=budget, check=check_review,
                                                  preserve_rejected=not explicit_edit and not self.require_quality_audits)
                    except ModelError as exc:
                        emit('review_error', lambda: {'error_type': type(exc).__name__, 'message': str(exc)})
                        if self.require_quality_audits or review_rebased or task == 'edit' or any('source_semantic:' in issue for issue in exc.issues):
                            raise
                        result.review_blocked = True
                        result.reviews.append('기능과 예외의 원문 대조를 완료하지 못했어.')
                    else:
                        if self.require_quality_audits and (quality_errors or review_trial is None):
                            raise ModelError('필드별 원문 검토를 완료하지 못했어.',kind='candidate_validation',
                                issues=quality_errors or ['field_review_not_applied'])
                        if checked.issues:
                            raise ModelError('원문 의미 검토를 통과하지 못했어.', kind='candidate_validation',
                                             issues=['source_semantic:' + issue for issue in checked.issues])
                        if review_rebased and (review_trial is None or not review_trial[2]):
                            raise ModelError('보완한 후보의 최종 원문 검토를 완료하지 못했어.',kind='candidate_validation',
                                issues=['source_review_recheck_required',*(review_trial[0].reviews if review_trial else [])])
                        emit('review_response', lambda: {'window_start': start, 'window_end': end,
                                                 'response': checked.model_dump(mode='json')})
                        if review_trial is None:
                            result.review_blocked = True
                            result.reviews.append('재검토 응답에서 원문 근거 또는 대상 번호를 확인하지 못했어.')
                        else:
                            trial, operations, verified = review_trial
                            result.review_blocked = result.review_blocked or not verified
                            result.reviews.extend(trial.reviews)
                            result.retry_links.extend(trial.retry_links)
                            result.semantic_actions.extend(trial.semantic_actions)
                            reviewed_windows += verified
                            emit('review_applied', lambda: {'operations': [op.model_dump(mode='json') | {
                                'reviewed_text': op._reviewed_text} for op in operations],
                                'warnings': list(result.reviews), 'semantic_actions': list(result.semantic_actions)})
            if explicit_edit and any(op.action == 'answer' or op.reply_to is not None for op in operations):
                raise ModelError('일반 수정과 질문 답변이 섞여 수정하지 않았어. /edit 또는 질문 번호로 구분해 줘.', kind='candidate_validation')
            apply_batch(result, self.template, operations, source, start, end, repair_links=self.repair is not None and not explicit_edit)
            for issue in result.retry_links[retry_start:]:
                for record in issue['records']:
                    key = record['path'].rpartition('.')[0], compact(record.get('item') or '')
                    if key in result.row_aliases:
                        record['item'] = result.row_aliases[key]
                    refs = record.get('value')
                    if isinstance(refs, list):
                        record['value'] = [result.state.public_ids.get(
                            result.row_aliases.get(('release_scope.features', compact(ref))), ref
                        ) for ref in refs]
            emit('applied', lambda: {'window_start': start, 'window_end': end,
                             'json': self.template.export(result.state),
                             'warnings': list(result.reviews),
                             'semantic_actions': list(result.semantic_actions)})


        result.source_review_verified = bool(source_windows and reviewed_windows == len(source_windows))
        if result.source_review_verified and not result.reviews:
            from storage.request_state import resolve_retried_input
            resolve_retried_input(result.state,source.text)
        if source.name and not result.replay and not result.reviews:
            result.state.documents.append(source.digest)
        ensure_public_ids(result.state)
        validate_state(self.template, result.state)
        emit('finish', lambda: {'json': self.template.export(result.state),
                        'warnings': list(result.reviews), 'saved': result.saved,
                        'question_count': len(result.state.questions)})
        return result


# 요구사항 처리기를 생성한다.
def build_processor(template: Template, extract: Callable[[dict], Extraction] | None = None,
                    *, review: Callable[[dict], SourceReview] | None = None,
                    assess: Callable[[dict], RequiredAssessment] | None = None,
                    answer: Callable[[dict], AnswerInterpretation] | None = None,
                    repair: Callable[[dict], SourceReview] | None = None,
                    suggest: Callable[[dict], AdvisoryDraft | AdvisoryResponse] | None = None,
                    review_completion: Callable[[dict], CompletionReview] | None = None,
                    decide: Callable[[dict], BoundDecisionAnswer] | None = None,
                    review_decision: Callable[[dict], BoundDecisionReview] | None = None,
                    plan_turn: Callable[[dict], TurnPlan] | None = None,
                    review_turn: Callable[[dict], TurnReview] | None = None,
                    review_questions: Callable[[dict], QuestionSemanticReview] | None = None,
                    review_platform: Callable[[dict], PlatformAssessment] | None = None,
                    require_semantic_audits: bool | None = None,
                    require_quality_audits: bool | None = None,
                    plan_request=None, review_request=None, provider: str | None = None) -> PlanningProcessor:
    return PlanningProcessor(template, extract, review=review, assess=assess, answer=answer, repair=repair,
                             suggest=suggest, review_completion=review_completion, decide=decide, review_decision=review_decision,
                             plan_turn=plan_turn, review_turn=review_turn,review_questions=review_questions,review_platform=review_platform,
                             require_semantic_audits=require_semantic_audits,require_quality_audits=require_quality_audits,
                             plan_request=plan_request,review_request=review_request,provider=provider)


# 요구사항 처리기의 일반 실행 진입점이다.
def process(processor: PlanningProcessor, state: ProjectState, text: str,
            source_name: str | None = None, *,
            trace: Callable[[str, dict], None] | None = None) -> TurnResult:
    return processor.run(state, text, source_name, trace=trace)
