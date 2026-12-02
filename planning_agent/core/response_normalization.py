# 중복 응답과 형식 차이를 정리하되 충돌하거나 다른 의미를 가진 모델 응답은 보존한다.

# LLM 출력과 변경 계획의 형식 정규화

# 입력된 순서를 유지하면서 중복 값 제거(같은 인용문이나 ID가 반복될 때 사용)
# 값의 순서를 유지하면서 완전히 같은 항목만 제거한다.
def unique(items):
    return list(dict.fromkeys(items))

# Pydantic 객체처럼 여러 정보를 담은 항목을 비교해서 동일한 항목만 하나로 합침
# 구조화 모델의 내용이 완전히 같은 중복 항목만 제거한다.
def unique_models(items):
    out=[]
    for item in items:
        if item not in out: out.append(item)
    return out

# LLM이 반환한 결과에서 안전하게 중복 제거할 수 있는 정보만 정리(요구사항의 뜻을 추측해 고치지는 않음)
# 응답 계약에 맞는 정규화를 적용하고 서로 다른 의미와 오류는 보존한다.
def normalize_model_response(value):
    from core.planning_schema import TurnPlan, TurnReview, CompletionReview, AdvisoryDraft, FEATURE_LINK_PATHS
    if isinstance(value,TurnPlan):
        result=value.model_copy(deep=True)
        for op in result.operations:
            op.quotes=unique(op.quotes)
            op.evidence_refs=unique(op.evidence_refs)
            if op.path in FEATURE_LINK_PATHS and isinstance(op.value,list):
                op.value=unique(op.value)
        result.question_decisions=unique_models(result.question_decisions)
        result.request_decisions=unique_models(result.request_decisions)
        return result
    if isinstance(value,TurnReview):
        result=value.model_copy(deep=True)
        result.reviewed_targets=unique(result.reviewed_targets)
        result.issues=unique(result.issues)
        result.coverage=unique_models(result.coverage)
        result.data_reviews=unique_models(result.data_reviews)
        result.field_reviews=unique_models(result.field_reviews)
        return result
    if isinstance(value,CompletionReview):
        result=value.model_copy(deep=True)
        result.reviewed_patch_ids=unique(result.reviewed_patch_ids)
        result.rejected_delivery_ids=unique(result.rejected_delivery_ids)
        result.conflicts=unique_models(result.conflicts)
        result.issues=unique(result.issues)
        result.delivery_updates=unique_models(result.delivery_updates)
        return result
    if isinstance(value,AdvisoryDraft):
        result=value.model_copy(deep=True)
        for exception in result.exceptions:exception.related_features=unique(exception.related_features)
        for patch in result.patches:patch.related_features=unique(patch.related_features)
        return result
    return value

