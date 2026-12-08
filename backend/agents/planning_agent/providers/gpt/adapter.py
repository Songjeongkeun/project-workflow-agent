from functools import cached_property
from providers.common.independent_review import IndependentReviewExtractor
from providers.gpt.runtime import GPTRuntime


class GPTExtractor(IndependentReviewExtractor):
    provider_name = 'gpt'
    preserve_form_completion_blocks = True
    _settings = None

    def __init__(self, settings=None):
        self._settings = settings

    @cached_property
    def runtime(self):
        return GPTRuntime(self._settings)
