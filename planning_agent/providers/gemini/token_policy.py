"""추론·출력 한도의 선택적 실험 정책. 기본 동작은 모델 기본값/기존 한도."""
from providers.common.transport import output_budget, OUTPUT_LIMIT


def _low_cost_generation(payload, contract, review):
    # 작업의 실제 계약/분할 표지로 판단한다. 특정 업무 내용이나 모델 이름을 사용하지 않는다.
    if review or payload.get('repair_kind') or payload.get('recovery_feedback'):
        return False
    return ((payload.get('extraction_part') in ('core', 'dependent', 'all') and contract == 'InitialSlotResponse')
            or contract in ('Plan', 'RequiredAssessment', 'AdvisoryDraft'))


# 요청 역할에 맞는 Gemini 추론 설정을 구한다.
def thinking_for(settings, payload, contract, *, review):
    if settings.thinking_level is not None:
        return settings.thinking_level, 'explicit'
    if settings.thinking_profile == 'balanced' and not payload.get('recovery_feedback'):
        if _low_cost_generation(payload, contract, review):
            return 'LOW', 'stage_profile'
        if review and contract == 'CompletionInventory' and not payload.get('repair_kind'):
            return 'MEDIUM', 'stage_profile'
    return None, 'provider_default'


# 요청의 응답 형식과 복구 상태에 맞춰 출력 한도를 계산한다.
def output_for(settings, payload, contract, *, review, thinking_level):
    base = output_budget(payload, review=review)
    legacy = min(OUTPUT_LIMIT, base * 2)
    # 추론이 기본/높음인 경우와 모든 검증·교정에는 기존 여유를 유지한다.
    # 잘린 응답의 재요청에도 기존 확대 정책을 사용한다.
    if (settings.output_policy == 'adaptive' and thinking_level in ('MINIMAL', 'LOW')
            and _low_cost_generation(payload, contract, review)):
        return min(legacy, max(16384, base * 3 // 2)), 'adaptive'
    return legacy, 'baseline'
