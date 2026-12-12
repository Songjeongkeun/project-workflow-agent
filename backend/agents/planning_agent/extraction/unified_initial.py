# 최초 TXT를 파싱하고 공통 검증·교정으로 요구사항 후보를 만든다.
from core.planning_logic import Source, TurnResult
from core.planning_schema import ensure_public_ids, validate_state
from extraction.unified_correction import review_and_correct_initial
from storage.initial_parser import parse_initial_text
from storage.request_state import resolve_retried_input


# 등록된 TXT를 파싱하고 공통 검증·교정을 거쳐 최초 요구사항으로 저장한다.
def ingest_parsed_initial(processor, state, text, source_name, *, trace=None, budget=None):
    source = Source(text=text, name=source_name)
    if source_name and source.digest in state.documents:
        return TurnResult(state=state.model_copy(deep=True), replay=True)
    parsed = parse_initial_text(text, processor.template)
    draft = parsed.draft()
    if trace:
        trace('unified_initial_parsed', {
            'source_sha256': source.digest, 'length': len(text),
            'slot_count': len(parsed.slots), 'field_count': len(draft.fields),
            'pending_count': len(parsed.pending),
            'pending': [{'path': s.path, 'local_key': s.row_key, 'status': s.status,
                         'reason': s.reason, 'start': s.start, 'end': s.end}
                        for s in parsed.pending],
            'draft': draft.model_dump(mode='json'),
        })
    # 하나의 의미 검토에서 보류 항목 보완과 후보 검증을 처리하며 사전 모델 추출이나 별도 검토기는 사용하지 않는다.
    corrected = review_and_correct_initial(processor.model, processor.template, state,
                                           draft, source, parsed=parsed, budget=budget, trace=trace)
    checked = corrected.validation
    result = checked.trial if checked.trial is not None and not checked.inspection.problems else TurnResult(
        state=state.model_copy(deep=True))
    result.source_review_verified = corrected.valid
    result.reviewed_project = corrected.valid
    if corrected.valid:
        if source_name and source.digest not in result.state.documents:
            result.state.documents.append(source.digest)
        resolve_retried_input(result.state, text)
    else:
        result.review_blocked = True
        result.state.assessment_pending = True
        result.reviews = list(dict.fromkeys([*checked.inspection.issues,
                                            *(f.description for f in checked.findings)]))
        if not result.reviews:
            result.reviews = ['원문 의미 검토를 완료하지 못했어.']
        if result.saved:
            result.updates.append('요구사항 초안을 저장했어. 의미 검토가 끝나지 않아 확정 및 인계를 보류했어.')
    ensure_public_ids(result.state)
    validate_state(processor.template, result.state)
    if trace:
        trace('unified_initial_finished', {'verified': corrected.valid, 'reason': corrected.reason,
              'saved': result.saved, 'correction_attempts': corrected.attempts, 'review_count': corrected.reviews,
              'issues': result.reviews, 'correction_errors': list(corrected.errors),
              'draft': corrected.draft.model_dump(mode='json')})
    return result
