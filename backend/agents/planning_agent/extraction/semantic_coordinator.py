# 독립 의미 검토와 허용 범위 교정을 조율하고 정상 후보를 보호하면서 결과를 재검증한다.

from __future__ import annotations
from core.model_runtime import ModelError, RETRYABLE_KINDS, recovery_pool, run_model_stage
from extraction.semantic_reviewer import SemanticReviewer
from extraction.semantic_replanning import classification_replan_scope, verified_replan
from extraction.semantic_correction import (
    correction_request,
    actual_changes,
    salvage_semantic_patch,
    build_correction_plan,
    trim_disputed_completion_appends,
    independent_completion_appends,
    checked_semantic_draft,
)
from extraction.structured_candidate import inspect_candidate
from extraction.semantic_evidence import apply_explicit_data_links, explicit_data_links, preserve_explicit_data_required
from extraction.semantic_validator import (
    validate_semantic_correction, new_change_errors,
    append_only_completion_changes, verified_final_completion_gaps,
)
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


# 거절된 교정 후보와 피드백을 현재 초안 기준으로 관리한다.
class _RejectedCorrections:
    # 거절 후보 기록과 피드백 저장 공간을 초기화한다.
    def __init__(self):
        self.feedback = None
        self._seen = set()
        self._candidates = []

    # 교정 실패의 피드백을 기록한다.
    def record_feedback(self, feedback):
        self.feedback = feedback
        signature = repr(feedback)
        if signature in self._seen:
            return False
        self._seen.add(signature)
        return True

    # 이미 거절된 교정 후보를 다시 확인할 수 있게 기록한다.
    def record_candidate(self, draft):
        self._candidates.append(draft.model_copy(deep=True))

    # 해당 교정 후보가 이전에 거절됐는지 확인한다.
    def contains_candidate(self, draft):
        return any(draft == prior for prior in self._candidates)

    # 현재 초안이 바뀌면 이전 거절 후보와 피드백을 초기화한다.
    def reset(self, *, independent):
        self.feedback = None
        if independent:
            self._candidates.clear()
            self._seen.clear()


# 검토기를 실행하고 검증된 교정만 기존 후보에 채택한다.
def review_and_repair(processor, base, draft, trial, source, start, end, payload, budget, trace, *,
                      form_completion_preserved=False):
    reviewer = SemanticReviewer(processor.model, processor.template, processor.fields,
                                source.text[start:end], start, payload, budget, trace)
    segments = reviewer.segments
    scoped = reviewer.scoped
    field_audit_required = reviewer.field_audit_required
    independent = getattr(processor.model, "supports_independent_semantic_recovery", False) is True

    if (field_audit_required and getattr(processor.model, 'supports_explicit_form_links', False) is True
            and base.initial_input_status == 'accepted' and not base.cells):
        if processor.template.fields.get('data_rules.fields.required') == 'bool':
            proposed = preserve_explicit_data_required(draft, reviewer.window, segments)
            if proposed is not draft:
                candidate, report = inspect_candidate(processor.template, base, proposed, source, start, end)
                if not report.problems:
                    if trace:
                        trace('structured_explicit_data_required', {'added': len(proposed.fields) - len(draft.fields)})
                    trial, draft = candidate, report.normalized
        links = explicit_data_links(draft, reviewer.window, segments)
        if links:
            proposed = apply_explicit_data_links(draft, links)
            candidate, report = inspect_candidate(processor.template, base, proposed, source, start, end)
            if not report.problems:
                trial, draft = candidate, report.normalized
                reviewer.explicit_links = links
                if trace:
                    trace('structured_explicit_data_links', {'window_start': start, 'rows': [
                        {'key': key, 'feature_keys': list(keys), 'source_ref': ref}
                        for key, (keys, ref, _) in links.items()]})

    try:
        if form_completion_preserved:
            from extraction.form_completion import matches_form_completion
            # 의미 교정을 시작하기 전에 최초 검사를 통과한 초안에서 감사 경로를 결정한다.
            reviewer.completion_auditor.allow_form_completion = (
                not base.cells and matches_form_completion(reviewer.window, processor.template.export(trial.state))
            )
        verdict = reviewer.review(trial, draft)
    except (ModelError, ConnectionError, TimeoutError) as exc:
        return trial, [f'원문 의미 검토 실패: {exc}', *getattr(exc, 'issues', ())]

    rejected = _RejectedCorrections()
    if not verdict.valid and budget.remaining <= 0:
        return trial, [*notes(verdict), '의미 복구 예산을 소진했어.']
    # 공유 예산을 기본으로 사용한다. 최종 검증에서 확인한 순수 추가 진척에만
    # 전체 요청에서 최대 한 번의 완료 조건 후속 교정을 허용한다.
    final_followup = False
    replanned = False
    for revision in range(1, budget.remaining + 2):
        if verdict.valid and not verdict.issues:
            return trial, []
        plan = build_correction_plan(verdict, processor.template, len(segments), draft, trial.state, scoped=scoped)
        extra_final = (budget.remaining <= 0 and final_followup
                       and not budget.final_completion_repair_used)
        if budget.remaining <= 0 and not extra_final:
            return trial, [*notes(verdict), *plan.warnings, '의미 복구 예산을 소진했어.']
        if not plan.allowed:
            if any(i.targets for i in verdict.issues):
                reason = '의미 복구 대상 참조 또는 교정 권한을 확인하지 못했어.'
            elif any(issue_locations(i) for i in verdict.issues):
                reason = '독립 판단이 보류되어 의미 복구 권한을 얻지 못했어.'
            else:
                reason = '의미 복구 대상이 지정되지 않았어.'
            return trial, [*notes(verdict), *plan.warnings, reason]
        prior_ledger = reviewer.ledger
        allowed = plan.allowed
        if extra_final:
            budget.final_completion_repair_used = True
            if trace:
                trace('structured_semantic_final_completion_followup', {
                    'window_start': start, 'revision': revision,
                    'remaining_issues': notes(verdict), 'retry_budget_remaining': budget.remaining})
        else:
            budget.remaining -= 1
        final_followup = False
        request = correction_request(payload, revision, plan, verdict, draft, trial.state, processor.template,
                                     segments, scoped=scoped, field_audit_required=field_audit_required,
                                     rejected_feedback=rejected.feedback)
        next_candidate = None
        next_draft = None
        accepted_patch = None

        # 교정 작업의 범위와 후보 생성 결과를 검사한다.
        def check_patch(raw_patch):
            nonlocal next_candidate, next_draft, accepted_patch
            result = validate_semantic_correction(raw_patch, template=processor.template, base=base,
                draft=draft, previous_state=trial.state, verdict=verdict, plan=plan, source=source,
                start=start, end=end, segments=segments, scoped=scoped, field_audit_required=field_audit_required,
                revision=revision, trace=trace, explicit_links=reviewer.explicit_links)
            if not result.errors:
                if reviewer.completion_auditor.allow_form_completion:
                    try:
                        reviewer.completion_auditor.verify_form_completion(
                            reviewer.window, processor.template.export(result.candidate.state))
                    except ModelError as exc:
                        return list(exc.issues)
                next_candidate, next_draft, accepted_patch = result.candidate, result.draft, result.patch
            return result.errors


        # 교정 전후 후보와 이전 오류를 다시 의미 검토한다.
        def recheck_candidate(candidate, candidate_draft, changes):
            return reviewer.recheck(candidate, candidate_draft, changes, verdict.issues,
                                    previous_draft=draft, previous_state=trial.state)

        # 교정 결과에서 새로 발생한 오류나 기존 내용 손실을 찾는다.
        def change_errors(checked, candidate_draft, changes):
            return new_change_errors(verdict, checked, changes, processor.template, draft,
                                     candidate_draft, segments=segments, strict=scoped)

        try:
            run_model_stage(processor.model.structured_correct, request, StructuredPatch,
                            'structured_correct', trace=trace, budget=budget, check=check_patch,
                            correction_response_recovery=independent)
            if next_candidate is None or next_draft is None or accepted_patch is None:
                return trial, [*notes(verdict), '검증된 의미 교정 후보가 없어.']
            patch = accepted_patch
            # 요청 대상이 아니라 정규화 후 실제 바뀐 모든 필드를 확인한다.
            changes = actual_changes(draft, next_draft)
            if not changes:
                return trial, [*notes(verdict), '의미 교정에서 실제 변경이 없어.']
            # 같은 초안과 판정에서 이미 거절된 후보는 오류 문구만 바뀌어서는 채택하지 않는다. 첫 거절 때는 별도 이견 검사를 허용한다.
            if independent and rejected.contains_candidate(next_draft):
                if trace:
                    trace('structured_semantic_patch_rejected', {'reason': 'repeated_rejected_candidate',
                          'window_start': start, 'revision': revision})
                return trial, [*notes(verdict), '동일한 교정 후보가 반복되어 의미 복구를 중단했어.']
            checked = recheck_candidate(next_candidate, next_draft, changes)
        except (ModelError, ConnectionError, TimeoutError) as exc:
            # 동일 후보를 유지하고, 공유 예산이 남은 복구 가능한 교정 실패만 새 시도로 보낸다.
            if (scoped and isinstance(exc, ModelError) and exc.kind in RETRYABLE_KINDS
                    and not getattr(exc, 'separate_transport_recovery', False)
                    and recovery_pool(exc.kind, correction_response_recovery=independent) == 'remaining'
                    and getattr(exc, 'failed_stage', '') == 'structured_correct' and budget.remaining > 0):
                if rejected.record_feedback({'reason': str(exc), 'issues': list(getattr(exc,'issues',()))}):
                    if trace:
                        trace('structured_semantic_retry_remaining_budget', {'window_start': start,
                              'revision': revision, 'retry_budget_remaining': budget.remaining, 'feedback': rejected.feedback})
                    continue
            return trial, [*notes(verdict), f'의미 복구 또는 재검토 실패: {exc}', *getattr(exc, 'issues', ())]
        if not checked.valid and not checked.issues:
            return trial, [*notes(verdict), '교정 후 의미 검토를 완료하지 못했어.']
        bad = change_errors(checked, next_draft, changes)
        # 독립 검토로 문제가 된 추가 내용을 다시 확인한다. 검토 문장의 해석만으로 문제를 해결 처리하지 않고, 같은 후보나 정확히 좁힌 후보를 다시 검사한다.
        if bad and independent and budget.review_remaining > 0:
            touched = {(c['path'], c['local_key']) for c in changes}
            appends = independent_completion_appends(draft, next_draft, touched)
            if all(targets and set(targets) <= appends for _, targets in bad):
                smaller = trim_disputed_completion_appends(draft, next_draft, patch, bad)
                retry_patch, retry_candidate, retry_draft = patch, next_candidate, next_draft
                if smaller is not None:
                    smaller_draft, errors = checked_semantic_draft(draft, smaller, allowed)
                    if not errors:
                        proposed, report = inspect_candidate(processor.template, base, smaller_draft, source, start, end)
                        if not report.problems:
                            retry_patch, retry_candidate, retry_draft = smaller, proposed, report.normalized
                retry_changes = actual_changes(draft, retry_draft)
                # 현재 후보의 독립 재검토는 허용하고, 이전 수정 단계에서 이미 거절한 후보만 제외한다.
                repeated_retry = independent and rejected.contains_candidate(retry_draft)
                if retry_changes and repeated_retry and trace:
                    trace('structured_semantic_duplicate_recheck_skipped', {
                        'window_start': start, 'revision': revision, 'path': 'disputed_append'})
                if retry_changes and not repeated_retry:
                    budget.review_remaining -= 1
                    reviewer.ledger = prior_ledger
                    if trace:
                        trace('structured_semantic_disputed_append_recheck', {
                            'window_start': start, 'revision': revision,
                            'trimmed': retry_patch is not patch,
                            'review_retry_remaining': budget.review_remaining})
                    try:
                        retry_checked = recheck_candidate(retry_candidate, retry_draft, retry_changes)
                        retry_bad = change_errors(retry_checked, retry_draft, retry_changes)
                        if (retry_checked.valid or retry_checked.issues) and not retry_bad:
                            patch, next_candidate, next_draft, changes, checked = (
                                retry_patch, retry_candidate, retry_draft, retry_changes, retry_checked)
                            bad = []
                    except (ModelError, ConnectionError, TimeoutError):
                        reviewer.ledger = prior_ledger
        if bad:
            rejected_draft = next_draft
            reviewer.ledger = prior_ledger
            # 독립 재분류의 원문과 기능 식별자가 같다면 이미 폐기한 교정 지시를 채택된 초안에 다시 적용하지 않는다.
            revised_prior = reviewer.reconcile_prior_classification(verdict, trial, draft)
            if revised_prior is not verdict:
                verdict = revised_prior
                rejected.reset(independent=independent)
                if trace:
                    trace('structured_semantic_classification_prior_revised', {'window_start': start,
                          'revision': revision, 'remaining_issues': notes(verdict)})
                if not verdict.issues:
                    if budget.remaining <= 0:
                        return trial, ['완료 조건 재분류 후 전체 검토 예산을 소진했어.']
                    budget.remaining -= 1
                    try:
                        verdict = reviewer.full_review(trial, draft, final=True)
                    except (ModelError, ConnectionError, TimeoutError) as exc:
                        return trial, [f'완료 조건 재분류 후 전체 검토 실패: {exc}', *getattr(exc, 'issues', ())]
                    if verdict.valid and not verdict.issues:
                        return trial, []
                if budget.remaining <= 0:
                    return trial, [*notes(verdict), '의미 복구 예산을 소진했어.']
                continue
            # 신규 오류가 변경된 필드에 귀속되고 독립적인 정상 변경이 남아 있으면 부분 후보를 재검증한다.
            # 모호한 전역 오류, 의존 그룹, 예산 부족 시에는 기존 후보 전체를 유지한다.
            if scoped and budget.remaining > 0 and all(targets for _, targets in bad):
                rejected_inspection = DraftInspection(next_draft, [], [])
                for issue, targets in bad:
                    rejected_inspection.add('semantic_change_regression:' + issue.description, sorted(targets,key=repr))
                partial = salvage_semantic_patch(processor.template, base, draft, patch, allowed,
                                                 verdict, source, start, end, rejected_inspection, separate_appends=independent)
                if partial is not None:
                    partial_patch, partial_candidate, partial_report, deferred = partial
                    partial_changes = actual_changes(draft, partial_report.normalized)
                    repeated_partial = independent and rejected.contains_candidate(partial_report.normalized)
                    if partial_changes and repeated_partial and trace:
                        trace('structured_semantic_duplicate_recheck_skipped', {
                            'window_start': start, 'revision': revision, 'path': 'partial_salvage'})
                    if partial_changes and not repeated_partial:
                        budget.remaining -= 1
                        try:
                            partial_checked = recheck_candidate(partial_candidate, partial_report.normalized,
                                                                partial_changes)
                        except (ModelError, ConnectionError, TimeoutError) as exc:
                            return trial, [*notes(verdict), f'부분 의미 교정 재검토 실패: {exc}', *getattr(exc,'issues',())]
                        if (partial_checked.valid or partial_checked.issues) and not change_errors(
                                partial_checked, partial_report.normalized, partial_changes):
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
                # 분류 이견으로 교정 대상 자체가 잘못된 경우에는 거절 후보의
                # 쓰기 권한을 승계하지 않고 마지막 채택 초안을 전체 독립 검토한다.
                scope = (classification_replan_scope(verdict, plan, bad, changes, draft,
                            processor.template, len(segments))
                         if scoped and independent and field_audit_required else None)
                if scope is not None:
                    if replanned or budget.remaining < 2:
                        return trial, [*notes(verdict), '교정 대상 재설정의 독립 검토 예산 또는 횟수가 부족해. 기존 초안을 유지했어.']
                    replanned = True
                    rejected.record_candidate(rejected_draft)
                    budget.remaining -= 1
                    if trace:
                        trace('structured_semantic_replan_started', {'window_start': start, 'revision': revision,
                            'scope': scope.request_context(), 'retry_budget_remaining': budget.remaining})
                    # 별도 검토 객체를 사용하여 거절 후보의 장부/완료 조건 증빙이
                    # 채택 초안에 유입되지 않게 한다. 원문과 복구 예산은 공유한다.
                    try:
                        fresh_reviewer = SemanticReviewer(processor.model, processor.template, processor.fields,
                            source.text[start:end], start, payload, budget, trace)
                        fresh_reviewer.explicit_links = dict(reviewer.explicit_links)
                        fresh_reviewer.completion_auditor.allow_form_completion = reviewer.completion_auditor.allow_form_completion
                        fresh = fresh_reviewer.full_review(trial, draft, previous_issues=verdict.issues,
                                    final=True, repair_replan=scope.request_context())
                        fresh_plan = build_correction_plan(fresh, processor.template, len(segments), draft,
                                                          trial.state, scoped=scoped)
                    except (ModelError, ConnectionError, TimeoutError) as exc:
                        if trace:
                            trace('structured_semantic_replan_rejected', {'reason': 'review_failed', 'window_start': start})
                        return trial, [*notes(verdict), f'교정 대상 재설정 검토 실패: {exc}', *getattr(exc, 'issues', ())]
                    if budget.remaining <= 0 or not verified_replan(verdict, plan, fresh, fresh_plan, scope):
                        if trace:
                            trace('structured_semantic_replan_rejected', {'reason': 'no_verified_plan_change',
                                'window_start': start, 'retry_budget_remaining': budget.remaining})
                        return trial, [*notes(verdict), '교정 대상 변경 또는 기존 사실 보존을 입증하지 못했어. 기존 초안을 유지했어.']
                    reviewer, verdict = fresh_reviewer, fresh
                    rejected.feedback = None  # 새 계획에 폐기된 오류 지시를 전달하지 않는다.
                    # 거절 후보 이력은 그대로 두어 동일 후보의 재생성을 차단한다.
                    if trace:
                        trace('structured_semantic_replan_accepted', {'window_start': start, 'revision': revision,
                            'previous_targets': sorted(plan.allowed, key=repr), 'new_targets': sorted(fresh_plan.allowed, key=repr),
                            'retry_budget_remaining': budget.remaining})
                    continue
                # 그 밖의 실패는 기존 복구 경로를 유지한다.
                if scoped and budget.remaining > 0:
                    if independent:
                        rejected.record_candidate(rejected_draft)
                    if rejected.record_feedback({'reason': reason, 'issues': [i.model_dump(mode='json') for i,_ in bad]}):
                        continue
                return trial, [*notes(verdict), '교정 중 기존 요구사항 손실 또는 신규 오류가 발견되어 교정안을 반영하지 않았어.']
        key_fn = issue_id if scoped else semantic_issue_key
        old_keys = {key_fn(i) for i in verdict.issues}
        new_keys = {key_fn(i) for i in checked.issues}
        old_completion = {issue_id(i): set(i._completion_fact['receipt']['missing_feature_ids'])
                          for i in verdict.issues if i._completion_gap and i._completion_fact}
        narrowed_completion = any(
            set(i._completion_fact['receipt']['missing_feature_ids']) < old_completion.get(issue_id(i), set())
            for i in checked.issues if i._completion_gap and i._completion_fact)
        if not (checked.valid and not checked.issues) and not (old_keys - new_keys) and not narrowed_completion:
            if trace:
                trace('structured_semantic_patch_rejected', {'reason': 'no_progress', 'issues': notes(checked)})
            return trial, [*notes(verdict), '의미 교정에서 확인된 해결 진척이 없어.']
        if trace:
            trace('structured_initial_semantic_patch', {'window_start': start, 'revision': revision,
                  'targets': request['repair_targets'], 'changes': changes,
                  'remaining_issues': notes(checked), 'retry_budget_remaining': budget.remaining})
        final_followup = (scoped and len(checked.issues) < len(verdict.issues)
                          and verified_final_completion_gaps(checked, next_draft, segments)
                          and append_only_completion_changes(changes, draft, next_draft, segments))
        trial, draft, verdict = next_candidate, next_draft, checked
        replanned = False
        rejected.reset(independent=independent)
    return trial, [] if verdict.valid and not verdict.issues else [*notes(verdict), *(['의미 복구 예산을 소진했어.'] if budget.remaining <= 0 else [])]
