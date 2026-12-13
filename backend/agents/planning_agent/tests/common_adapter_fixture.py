# 공통 계약의 기록 응답을 사용하는 테스트 도우미이며 실제 모델 어댑터는 아니다.
from functools import cached_property
from extraction.form_completion import preserve_form_completion
from providers.common.extractor import CommonExtractor


class RecordedCommonAdapter(CommonExtractor):
    preserve_form_completion_blocks = True

    @cached_property
    def runtime(self):
        return super().runtime

    def structured_extract(self, payload):
        return preserve_form_completion(super().structured_extract(payload), payload)
