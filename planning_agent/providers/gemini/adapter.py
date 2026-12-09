from functools import cached_property
from providers.common.extractor import CommonExtractor
from providers.common.independent_review import IndependentReviewExtractor
from providers.gemini.runtime import GeminiRuntime, GeminiSettings, INDEPENDENT_REVIEW_MODELS


class GeminiExtractor(CommonExtractor):
    provider_name = 'gemini'

    def __init__(self, settings=None):
        self._settings = settings

    # Gemini 요청 실행기를 필요할 때 생성한다.
    @cached_property
    def runtime(self):
        return GeminiRuntime(self._settings)

    # Gemini의 구조화 추출 결과에 공식 양식 근거를 보존한다.
    def structured_extract(self, payload):
        from providers.gemini.source_constraints import preserve_explicit_constraints
        draft = super().structured_extract(payload)
        return preserve_explicit_constraints(draft, payload, trace=getattr(self, '_usage_trace', None))


class GeminiIndependentExtractor(IndependentReviewExtractor, GeminiExtractor):
    preserve_form_completion_blocks = True

    # 완료 기준의 Gemini 반영 검토 결과를 공통 계약에 맞춘다.
    def review_completion_coverage(self, payload):
        from providers.gemini.review_response import normalize_explicit_undecided
        result = super().review_completion_coverage(payload)
        return normalize_explicit_undecided(result, payload, trace=getattr(self, '_usage_trace', None))


# 지정한 환경 설정으로 Gemini 추출기를 생성한다.
def create_gemini_extractor():
    settings = GeminiSettings.from_env()
    extractor = (GeminiIndependentExtractor if settings.model.removeprefix('models/') in INDEPENDENT_REVIEW_MODELS
                 else GeminiExtractor)
    return extractor(settings)
