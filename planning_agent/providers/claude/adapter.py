# Claude 전용 실행기와 공급자 전송 옵션만 연결한다.
from functools import cached_property

from core.planning_schema import AdvisoryDraft
from extraction.form_completion import form_completion_review_guidance, preserve_form_completion
from providers.common.extractor import CommonExtractor
from providers.common.prompts import system_prompt
from providers.claude.runtime import ClaudeRuntime


class ClaudeExtractor(CommonExtractor):
    provider_name = 'anthropic'
    preserve_form_completion_blocks = True

    @cached_property
    def runtime(self):
        return ClaudeRuntime()

    def structured_extract(self, payload):
        return preserve_form_completion(super().structured_extract(payload), payload)

    def request(self, payload: dict, prompt: str, response_format, *, review=False):
        if review:
            prompt += form_completion_review_guidance(payload)
        # 기존 AdvisoryDraft native schema 실패 회피 정책을 유지한다.
        if response_format is AdvisoryDraft:
            return self.runtime.request(payload, system_prompt(), prompt, response_format,
                                        review=review, trace=getattr(self, '_usage_trace', None),
                                        prefer_native=False)
        return super().request(payload, prompt, response_format, review=review)
