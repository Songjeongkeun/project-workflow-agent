# 독립 의미 검토와 허용 범위 교정을 조율하고 정상 후보를 보호하면서 결과를 재검증한다.

from __future__ import annotations
from core.model_runtime import ModelError, RETRYABLE_KINDS, run_model_stage
from extraction.semantic_reviewer import SemanticReviewer
from extraction.semantic_correction import (
    correction_request,
    actual_changes,
    salvage_semantic_patch,
    build_correction_plan,
)
from extraction.semantic_validator import validate_semantic_correction, new_change_errors
from extraction.structured_contracts import (
    issue_id,
    issue_locations,
    semantic_issue_key,
    DraftInspection,
    StructuredPatch,
)


# 의미 검토 판정을 사용자·진단용 오류 설명으로 정리한다.
def notes(verdict):
    messages = [i.description for i in verdict.issues]
    if not verdict.valid and not messages:
        messages.append('의미 검토가 미완료됐지만 구체적인 교정 대상이 없어.')
    return messages


# 검토기를 실행하고 검증된 교정만 기존 후보에 채택한다.
def review_and_repair(processor, base, draft, trial, source, start, end, payload, budget, trace):
    reviewer = SemanticReviewer(processor.model, processor.template, processor.fields,
                                source.text[start:end], start, payload, budget, trace)
    segments = reviewer.segments
    scoped = reviewer.scoped
    field_audit_required = reviewer.field_audit_required

    try:
        verdict = reviewer.review(trial, draft)
    except (ModelError, ConnectionError, TimeoutError) as exc:
        return trial, [f'원문 의미 검토 실패: {exc}', *getattr(exc, 'issues', ())]

    rejected_feedback = None
    seen_rejected = set()
    if not verdict.valid and budget.remaining <= 0:
        return trial, [*notes(verdict), '의미 복구 예산을 소진했어.']
    # 별도 의미 교정 횟수 제한 없이 남은 공유 복구 예산 안에서만 교정한다.
    for revision in range(1, budget.remaining + 1):
        if verdict.valid and not verdict.issues:
            return trial, []
        plan = build_correction_plan(verdict, processor.template, len(segments), draft, trial.state, scoped=scoped)
        if budget.remaining <= 0:
            return trial, [*notes(verdict), *plan.warnings, '의미 복구 예산을 소진했어.']
        if not plan.original_allowed:
            if any(i.targets for i in verdict.issues):
                reason = '의미 복구 대상 참조 또는 교정 권한을 확인하지 못했어.'
            elif any(issue_locations(i) for i in verdict.issues):
                reason = '독립 판단이 보류되어 의미 복구 권한을 얻지 못했어.'
            else:
                reason = '의미 복구 대상이 지정되지 않았어.'
            return trial, [*notes(verdict), *plan.warnings, reason]
        prior_ledger = reviewer.ledger
        allowed = plan.allowed
        budget.remaining -= 1
        request = correction_request(payload, revision, plan, verdict, draft, trial.state, processor.template,
                                     segments, scoped=scoped, field_audit_required=field_audit_required,
                                     rejected_feedback=rejected_feedback)
        next_candidate = None
        next_draft = None
        accepted_patch = None

        def check_patch(raw_patch):
            nonlocal next_candidate, next_draft, accepted_patch
            result = validate_semantic_correction(raw_patch, template=processor.template, base=base,
                draft=draft, previous_state=trial.state, verdict=verdict, plan=plan, source=source,
                start=start, end=end, segments=segments, scoped=scoped, field_audit_required=field_audit_required,
                revision=revision, trace=trace)
            if not result.errors:
                next_candidate, next_draft, accepted_patch = result.candidate, result.draft, result.patch
            return result.errors


        try:
            patch = run_model_stage(processor.model.structured_correct, request, StructuredPatch,
                                    'structured_correct', trace=trace, budget=budget, check=check_patch)
            if next_candidate is None or next_draft is None or accepted_patch is None:
                return trial, [*notes(verdict), '검증된 의미 교정 후보가 없어.']
            patch = accepted_patch
            # 요청 대상이 아니라 정규화 후 실제 바뀐 모든 필드를 확인한다.
            changes = actual_changes(draft, next_draft)
            if not changes:
                return trial, [*notes(verdict), '의미 교정에서 실제 변경이 없어.']
            checked = reviewer.recheck(next_candidate, next_draft, changes, verdict.issues,
                                       previous_draft=draft, previous_state=trial.state)
        except (ModelError, ConnectionError, TimeoutError) as exc:
            # 동일 후보를 유지하고, 공유 예산이 남은 복구 가능한 교정 실패만 새 시도로 보낸다.
            if (scoped and isinstance(exc, ModelError) and exc.kind in RETRYABLE_KINDS
                    and getattr(exc, 'failed_stage', '') == 'structured_correct' and budget.remaining > 0):
                rejected_feedback = {'reason': str(exc), 'issues': list(getattr(exc,'issues',()))}
                signature = repr(rejected_feedback)
                if signature not in seen_rejected:
                    seen_rejected.add(signature)
                    if trace:
                        trace('structured_semantic_retry_remaining_budget', {'window_start': start,
                              'revision': revision, 'retry_budget_remaining': budget.remaining, 'feedback': rejected_feedback})
                    continue
            return trial, [*notes(verdict), f'의미 복구 또는 재검토 실패: {exc}', *getattr(exc, 'issues', ())]
        if not checked.valid and not checked.issues:
            return trial, [*notes(verdict), '교정 후 의미 검토를 완료하지 못했어.']
        bad = new_change_errors(verdict, checked, changes, processor.template, draft, next_draft, segments=segments, strict=scoped)
        if bad:
            reviewer.ledger = prior_ledger
            # 신규 오류가 변경된 필드에 귀속되고 독립적인 정상 변경이 남아 있으면 부분 후보를 재검증한다.
            # 모호한 전역 오류, 의존 그룹, 예산 부족 시에는 기존 후보 전체를 유지한다.
            if scoped and budget.remaining > 0 and all(targets for _, targets in bad):
                rejected = DraftInspection(next_draft, [], [])
                for issue, targets in bad:
                    rejected.add('semantic_change_regression:' + issue.description, sorted(targets,key=repr))
                partial = salvage_semantic_patch(processor.template, base, draft, patch, allowed,
                                                 verdict, source, start, end, rejected)
                if partial is not None:
                    partial_patch, partial_candidate, partial_report, deferred = partial
                    partial_changes = actual_changes(draft, partial_report.normalized)
                    if partial_changes:
                        budget.remaining -= 1
                        try:
                            partial_checked = reviewer.recheck(partial_candidate, partial_report.normalized,
                                                       partial_changes, verdict.issues, previous_draft=draft, previous_state=trial.state)
                        except (ModelError, ConnectionError, TimeoutError) as exc:
                            return trial, [*notes(verdict), f'부분 의미 교정 재검토 실패: {exc}', *getattr(exc,'issues',())]
                        if (partial_checked.valid or partial_checked.issues) and not new_change_errors(
                                verdict, partial_checked, partial_changes, processor.template, draft, partial_report.normalized, segments=segments, strict=scoped):
                            if trace:
                                trace('structured_semantic_regression_partial', {'window_start': start,
                                      'revision': revision, 'deferred_targets': [{'path':p,'local_key':k} for p,k in sorted(deferred,key=repr)],
                                      'retry_budget_remaining': budget.remaining})
                            patch, next_candidate, next_draft, changes, checked = (partial_patch, partial_candidate,
                                partial_report.normalized, partial_changes, partial_checked)
                            bad = []
            if bad:
                reviewer.ledger = prior_ledger
                reason = 'regression' if any(i.kind == 'regression' for i,_ in bad) else 'new_changed_field_error'
                if trace:
                    trace('structured_semantic_patch_rejected', {'reason': reason, 'issues': [i.description for i,_ in bad]})
                # 실패한 변경값은 채택하지 않고 다음 시도는 이전 후보와 실패 이유만 사용한다.
                if scoped and budget.remaining > 0:
                    rejected_feedback = {'reason': reason, 'issues': [i.model_dump(mode='json') for i,_ in bad]}
                    signature = repr(rejected_feedback)
                    if signature not in seen_rejected:
                        seen_rejected.add(signature)
                        continue
                return trial, [*notes(verdict), '교정 중 기존 요구사항 손실 또는 신규 오류가 발견되어 교정안을 반영하지 않았어.']
        key_fn = issue_id if scoped else semantic_issue_key
        old_keys = {key_fn(i) for i in verdict.issues}
        new_keys = {key_fn(i) for i in checked.issues}
        if not (checked.valid and not checked.issues) and not (old_keys - new_keys):
            if trace:
                trace('structured_semantic_patch_rejected', {'reason': 'no_progress', 'issues': notes(checked)})
            return trial, [*notes(verdict), '의미 교정에서 확인된 해결 진척이 없어.']
        if trace:
            trace('structured_initial_semantic_patch', {'window_start': start, 'revision': revision,
                  'targets': request['repair_targets'], 'changes': changes,
                  'remaining_issues': notes(checked), 'retry_budget_remaining': budget.remaining})
        trial, draft, verdict = next_candidate, next_draft, checked
        rejected_feedback = None
    return trial, [] if verdict.valid and not verdict.issues else [*notes(verdict), *(['의미 복구 예산을 소진했어.'] if budget.remaining <= 0 else [])]
