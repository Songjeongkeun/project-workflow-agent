# 지원 공급자가 공통으로 사용하는 독립 원문 검토와 교정 요청을 처리한다.
from providers.common.extractor import CommonExtractor


# 독립 검토 요청을 처리하는 공통 모델 실행 기능을 제공한다.
class IndependentReviewExtractor(CommonExtractor):
    supports_separate_review_recovery = True
    supports_independent_semantic_recovery = True
    supports_scoped_completion_classification = True
    supports_explicit_form_links = True
    preserve_form_completion_blocks = False

    # 독립 검토용 구조화 초안을 추출한다.
    def structured_extract(self, payload):
        draft = super().structured_extract(payload)
        if not self.preserve_form_completion_blocks:
            return draft
        from extraction.form_completion import preserve_form_completion
        return preserve_form_completion(draft, payload)

    # 완료 조건에 해당하는 원문 사실과 분류를 검토한다.
    def completion_inventory(self, payload):
        if 'classification_scope' not in payload:
            from extraction.completion_coverage import request_completion_inventory
            return request_completion_inventory(self.request, payload, trace=getattr(self, '_usage_trace', None),
                                                partial_retry=True)
        from providers.gpt.completion_transport import reclassify_known_facts
        return reclassify_known_facts(self.request, payload, trace=getattr(self, '_usage_trace', None))

    # 원문 사실별로 현재 완료 기준에 반영됐는지 검토한다.
    def review_completion_coverage(self, payload):
        from extraction.completion_coverage import request_completion_coverage
        from providers.gpt.completion_transport import review_known_facts
        trace = getattr(self, '_usage_trace', None)
        # 독립 검토 응답을 받아 지정된 계약으로 변환한다.
        def receive(wire, prompt, schema, *, review):
            return review_known_facts(self.request, wire, prompt, trace=trace)
        # 기존 인덱스 보정과 공통 근거 검사를 그대로 적용한다.
        return request_completion_coverage(receive, payload, trace=trace)

    # 독립 검토 경로가 사용하는 교정 응답 계약을 선택한다.
    def correction_response_contract(self, payload, schema, *, indexed):
        if not indexed or payload.get('repair_kind') != 'semantic' or 'repair_targets' not in payload:
            return schema
        from core.model_runtime import ModelError
        from providers.gpt.correction_contract import scoped_patch_contract
        try:
            return scoped_patch_contract(payload)
        except ValueError as exc:
            raise ModelError('의미 교정 응답 범위를 구성하지 못했어.', kind='request_payload',
                             issues=[str(exc)]) from exc

    # 검토 단계에 맞는 프롬프트와 응답 형식으로 요청한다.
    def structured_review(self, payload):
        from providers.gpt.response import (normalize_accuracy_issue_indices,
                                            normalize_pending_recheck_validity)
        response = super().structured_review(payload)
        trace = getattr(self, '_usage_trace', None)
        phase = payload.get('review_phase')
        if phase == 'accuracy':
            return normalize_accuracy_issue_indices(response, payload, trace=trace)
        if phase == 'recheck':
            return normalize_pending_recheck_validity(response, payload, trace=trace)
        return response
