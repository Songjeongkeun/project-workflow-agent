# 최초 입력의 추출·구조 교정·독립 의미 검토를 수행하고 검증된 결과 또는 미완료 초안을 보존한다.

from __future__ import annotations
from core.object_contract import CORRECT_PROMPT, initial_extract_prompt
from core.planning_logic import Source, TurnResult, review_segments
from core.planning_schema import IDENTITIES, ProjectState, ensure_public_ids, validate_state
from extraction.semantic_coordinator import review_and_repair
from extraction.semantic_evidence import preserve_conditional_data_purpose
from extraction.semantic_reviewer import REVIEW_PROMPT
from extraction.semantic_correction import (
    inspect_semantic_patch,
    preserve_missing_values,
    salvage_semantic_patch,
    NULL_CLEAR_FIELDS,
    filter_semantic_patch,
    normalize_semantic_nulls,
    normalize_semantic_removal_paths,
    semantic_clear_targets,
    semantic_permissions,
)
from extraction.structured_contracts import (
    semantic_issue_key,
    DraftInspection,
    DraftProblem,
    Key,
    SemanticIssue,
    SemanticTarget,
    StructuredDraft,
    StructuredField,
    StructuredPatch,
    StructuredPatchTarget,
    StructuredVerdict,
)
from extraction.semantic_references import (
    normalize_semantic_row_targets,
    normalize_semantic_verdict,
    semantic_row_alias,
    semantic_row_aliases,
    semantic_row_key,
)
from extraction.structured_candidate import (
    _QUOTE_ELLIPSIS,
    _QUOTE_ENDINGS,
    _normalize_report,
    apply_patch,
    apply_structural_patch,
    build_candidate,
    canonical_semantic_patch,
    inspect_candidate,
    inspect_structural_repair,
    invalid_structural_quote_count,
    normalize_draft,
    normalized_feature_keys,
    resolve_initial_quote,
    structural_draft_signature,
    structural_problem_counts,
    structural_quote_hints,
)


# 최초 입력을 추출·구조 검사·의미 검토하고 검증 상태와 원문 근거를 함께 보존한다.
def ingest_initial(processor, state: ProjectState, text: str, source_name=None, *, trace=None, budget=None):
    from core.model_runtime import run_model_stage, RecoveryBudget, ModelError
    from extraction.initial_strategy import initial_source_windows
    from storage.request_state import resolve_retried_input
    from core.object_contract import STRUCTURAL_CORRECT_PROMPT
    source = Source(text=text, name=source_name)
    result = TurnResult(state=state.model_copy(deep=True), replay=bool(source_name and source.digest in state.documents))
    if result.replay:
        return result
    if budget is None:
        budget = RecoveryBudget()
    if trace:
        from hashlib import sha256
        from extraction.semantic_reviewer import REVIEW_PROMPTS
        from core.object_contract import SEMANTIC_INDEXED_CORRECT_PROMPT
        trace('structured_initial_start', {
            'source_sha256': source.digest,
            'length': len(text),
            'extract_prompt_sha256': sha256(initial_extract_prompt(text).encode('utf-8')).hexdigest(),
            'correct_prompt_sha256': sha256(CORRECT_PROMPT.encode('utf-8')).hexdigest(),
            'structural_correct_prompt_sha256': sha256(STRUCTURAL_CORRECT_PROMPT.encode('utf-8')).hexdigest(),
            'review_prompt_sha256': sha256(REVIEW_PROMPT.encode('utf-8')).hexdigest(),
            'scoped_review_prompt_sha256': {k: sha256(v.encode('utf-8')).hexdigest() for k,v in REVIEW_PROMPTS.items()},
            'indexed_semantic_correct_prompt_sha256': sha256(SEMANTIC_INDEXED_CORRECT_PROMPT.encode('utf-8')).hexdigest(),
        })

    # 오류 상황에서 처리 단계, 검증 메시지를 담은 ModelError를 만드는 내부 함수
    def failure(message, stage, errors):
        error = ModelError(message, kind='candidate_validation', issues=errors)
        error.failed_stage = stage
        return error

    for start, end in initial_source_windows(text, trace=trace):
        window = text[start:end]
        payload = {'source_text': window, 'previous_context': text[max(0, start-800):start],
                   'fields': processor.fields, 'identities': {k: v for k, v in IDENTITIES.items() if k in processor.template.rows},
                   'existing': processor.template.export(result.state)}
        revision = 0
        seen_structural_drafts = set()
        last_errors = []
        from extraction.initial_strategy import extract_initial_window
        draft = extract_initial_window(processor.model, payload, budget, trace)
        form_completion_preserved = draft._form_completion_preserved
        while True:
            if trace:
                trace('structured_initial_cycle', {'window_start': start, 'revision': revision, 'prior_errors': last_errors})
            trial, report = inspect_candidate(processor.template, result.state, draft, source, start, end)
            if trace and report.conversions:
                trace('structured_initial_normalized', {'window_start': start, 'revision': revision, 'conversions': report.conversions})
            if report.problems:
                last_errors = report.issues
                targets = [{'path': p, 'key': k} for p, k in sorted(report.targets, key=repr)]
                if trace:
                    trace('structured_initial_structure_rejected', {'window_start': start, 'revision': revision,
                        'issues': last_errors, 'repair_targets': targets, 'draft': draft.model_dump(mode='json')})
                if not report.targets or any(not p.targets for p in report.problems):
                    raise failure('구조화 후보의 상태 검증을 복구할 수 없어.', 'structured_validation', last_errors)
                signature = structural_draft_signature(draft)
                if signature in seen_structural_drafts:
                    raise failure('동일한 구조 검증 오류가 반복되어 복구를 중단했어.', 'structured_validation', last_errors)
                seen_structural_drafts.add(signature)
                # 고정 2회 제한 대신 기존 입력 전체의 공유 복구 예산과 실제 진척을 함께 사용한다.
                if budget.remaining <= 0:
                    raise failure('구조화 후보의 복구 예산을 소진했어.', 'structured_validation', last_errors)
                budget.remaining -= 1
                revision += 1
                request = {**payload, 'revision': revision, 'repair_kind': 'structure', 'repair_targets': targets,
                           'repair_problems': [{'issue': p.message, 'targets': [{'path': path, 'key': key}
                                               for path, key in p.targets]} for p in report.problems],
                           'quote_hints': structural_quote_hints(draft, report.targets, window),
                           'correction_feedback': last_errors, 'previous_draft': draft.model_dump(mode='json')}
                checked = None

                # LLM이 반환한 구조 교정안의 범위와 실제 복구 진척을 사전에 검사하는 콜백
                def check_repair(patch):
                    nonlocal checked
                    checked = inspect_structural_repair(processor.template, result.state, draft, patch, report,
                                                        source, start, end, seen=seen_structural_drafts)
                    return checked[2]

                patch = run_model_stage(processor.model.structured_correct, request, StructuredPatch,
                                        'structured_correct', trace=trace, budget=budget, check=check_repair)
                # 성공 판정을 받은 동일 후보만 사용한다. 미해결 상태는 전체 구조 검사에서 다시 확인한다.
                if checked is None or checked[2] or checked[0] is None:
                    raise failure('검증된 구조 교정 후보가 없어.', 'structured_validation', last_errors)
                canonical = canonical_semantic_patch(draft, patch)
                draft, next_report, _ = checked
                if trace:
                    trace('structured_initial_structure_patch', {'window_start': start, 'revision': revision,
                        'upsert': len(canonical.upsert), 'remove': len(canonical.remove),
                        'normalized_replacements': len(patch.remove) - len(canonical.remove),
                        'before_issues': last_errors, 'remaining_issues': next_report.issues,
                        'retry_budget_remaining': budget.remaining})
                continue

            # 구조 검증을 통과한 후보는 의미 검토 실패 시에도 미확정 초안으로 보존한다.
            if start == 0 and end == len(text) and form_completion_preserved:
                from extraction.form_completion import preserve_form_policies

                preserved = preserve_form_policies(report.normalized, payload)
                if processor.template.fields.get('data_rules.fields.purpose') == 'text':
                    preserved = preserve_conditional_data_purpose(preserved, window, review_segments(window))
                if preserved is not report.normalized:
                    preserved_trial, preserved_report = inspect_candidate(
                        processor.template, result.state, preserved, source, start, end)
                    if not preserved_report.problems:
                        if trace:
                            original = {(field.path, field.local_key): field for field in report.normalized.fields}
                            paths = [field.path for field in preserved.fields
                                     if field != original.get((field.path, field.local_key))]
                            trace('formal_policy_fields_preserved', {'paths': paths})
                        trial, report = preserved_trial, preserved_report
            trial, issues = review_and_repair(processor, result.state, report.normalized, trial,
                                              source, start, end, payload, budget, trace,
                                              form_completion_preserved=form_completion_preserved)
            result.state = trial.state
            result.saved += trial.saved
            if issues:
                result.reviews.extend(issues)
                if trace:
                    trace('structured_initial_semantic_unresolved', {'window_start': start, 'issues': issues})
            elif trace:
                trace('structured_initial_accepted', {'window_start': start, 'revision': revision, 'saved': trial.saved})
            break
    result.reviews = list(dict.fromkeys(result.reviews))
    result.source_review_verified = not result.reviews
    result.reviewed_project = result.source_review_verified
    if result.reviews:
        result.review_blocked = True
        result.state.assessment_pending = True
        result.updates.append('요구사항 초안을 저장했어. 의미 검토가 끝나지 않아 확정 및 인계를 보류했어.')
    else:
        if source_name and source.digest not in result.state.documents:
            result.state.documents.append(source.digest)
        resolve_retried_input(result.state, text)
    ensure_public_ids(result.state)
    validate_state(processor.template, result.state)
    if trace:
        trace('finish', {'json': processor.template.export(result.state), 'saved': result.saved, 'structured_initial': True, 'warnings': result.reviews})
    return result
