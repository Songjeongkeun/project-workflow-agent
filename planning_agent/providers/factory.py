# 선택한 모델 공급자만 생성한다. SDK 및 API 키 검사는 기존 실제 호출 시점에 유지한다.
from providers.common.extractor import CommonExtractor
from providers.settings import OPERATING_PROVIDER, selected_provider, validate_operating_provider


# 모델 선택 환경 변수와 관계없이 운영용 추출기를 생성한다.
def create_extractor(provider: str | None = None) -> CommonExtractor:
    validate_operating_provider(provider)
    from providers.gpt.adapter import GPTExtractor
    from providers.gpt.runtime import DEFAULT_MODEL, GPTSettings

    return GPTExtractor(GPTSettings.from_env(model=DEFAULT_MODEL))


# 비교 실험에서 선택한 공급자에 맞는 추출기를 생성한다.
def create_experiment_extractor(provider: str | None = None) -> CommonExtractor:
    name = selected_provider(provider)
    if name == 'claude':
        from providers.claude.adapter import ClaudeExtractor
        return ClaudeExtractor()
    if name == 'gemini':
        from providers.gemini.adapter import create_gemini_extractor
        return create_gemini_extractor()
    if name == OPERATING_PROVIDER:
        from providers.gpt.adapter import GPTExtractor
        return GPTExtractor()
    raise AssertionError('등록되지 않은 모델 공급자')
