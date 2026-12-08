"""Independent source review and correction shared by compatible runtimes."""
from providers.common.extractor import CommonExtractor


class IndependentReviewExtractor(CommonExtractor):
    supports_separate_review_recovery = True
    supports_independent_semantic_recovery = True
    supports_scoped_completion_classification = True
    supports_explicit_form_links = True
    preserve_form_completion_blocks = False

    def structured_extract(self, payload):
        draft = super().structured_extract(payload)
        if not self.preserve_form_completion_blocks:
            return draft
        from extraction.form_completion import preserve_form_completion
        return preserve_form_completion(draft, payload)

    def completion_inventory(self, payload):
        if 'classification_scope' not in payload:
            from extraction.completion_coverage import request_completion_inventory
            return request_completion_inventory(self.request, payload, trace=getattr(self, '_usage_trace', None),
                                                partial_retry=True)
        from providers.gpt.completion_transport import reclassify_known_facts
        return reclassify_known_facts(self.request, payload, trace=getattr(self, '_usage_trace', None))

    def review_completion_coverage(self, payload):
        from extraction.completion_coverage import request_completion_coverage
        from providers.gpt.completion_transport import review_known_facts
        trace = getattr(self, '_usage_trace', None)
        def receive(wire, prompt, schema, *, review):
            return review_known_facts(self.request, wire, prompt, trace=trace)
        # Existing index normalization and all common receipt checks still apply.
        return request_completion_coverage(receive, payload, trace=trace)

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
