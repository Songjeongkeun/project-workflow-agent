# GPT 실행기를 생성한다. SDK와 API 키 검사는 첫 실제 요청 시 수행한다.
from providers.common.extractor import CommonExtractor
from providers.settings import validate_operating_provider


# 지원하는 GPT 실행기를 설정에 따라 생성한다.
def create_extractor(provider: str | None = None) -> CommonExtractor:
    validate_operating_provider(provider)
    from providers.gpt.adapter import GPTExtractor
    from providers.gpt.runtime import GPTSettings

    return GPTExtractor(GPTSettings.from_env())
