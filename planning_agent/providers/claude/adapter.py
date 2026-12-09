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

    # Claude 요청 실행기를 필요할 때 생성한다.
    @cached_property
    def runtime(self):
        return ClaudeRuntime()

    # 공통 추출 결과에 양식 기반 완료 기준을 보존한다.
    def structured_extract(self, payload):
        return preserve_form_completion(super().structured_extract(payload), payload)

    # Claude 요청에 검토 또는 생성 옵션을 연결한다.
    def request(self, payload: dict, prompt: str, response_format, *, review=False):
        if review:
            prompt += form_completion_review_guidance(payload)
        # 기존 AdvisoryDraft native schema 실패 회피 정책을 유지한다.
        if response_format is AdvisoryDraft:
            return self.runtime.request(payload, system_prompt(), prompt, response_format,
                                        review=review, trace=getattr(self, '_usage_trace', None),
                                        prefer_native=False)
        return super().request(payload, prompt, response_format, review=review)
