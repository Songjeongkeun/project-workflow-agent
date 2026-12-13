from functools import cached_property
from providers.common.independent_review import IndependentReviewExtractor
from providers.gpt.runtime import GPTRuntime


# 공통 추출·검토 기능을 GPT 실행기에 연결한다.
class GPTExtractor(IndependentReviewExtractor):
    provider_name = 'gpt'
    preserve_form_completion_blocks = True
    _settings = None

    # GPT 어댑터에 실행 설정을 저장한다.
    def __init__(self, settings=None):
        self._settings = settings

    # GPT 요청 실행기를 필요할 때 생성한다.
    @cached_property
    def runtime(self):
        return GPTRuntime(self._settings)

    # 공통 의미 검토 요청을 GPT로 전송한다.
    def unified_review(self, payload):
        from extraction.unified_validation import REVIEW_PROMPT, UnifiedReviewResponse
        return self.request(payload, REVIEW_PROMPT, UnifiedReviewResponse, review=True)

    # 공통 교정 요청을 GPT로 전송한다.
    def unified_correct(self, payload):
        from extraction.unified_correction import CORRECTION_PROMPT, UnifiedCorrectionResponse
        return self.request(payload, CORRECTION_PROMPT, UnifiedCorrectionResponse)
