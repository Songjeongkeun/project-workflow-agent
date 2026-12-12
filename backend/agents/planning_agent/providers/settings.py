# 운영 공급자는 GPT이며 기존 CLI 별칭은 유지한다.
from core.model_runtime import ModelError

OPERATING_PROVIDER = 'gpt'
PROVIDER_ALIASES = {'gpt': OPERATING_PROVIDER, 'openai': OPERATING_PROVIDER}


# 현재 운영에서 지원하는 GPT 공급자인지 검사한다.
def validate_operating_provider(provider: str | None) -> None:
    if provider is not None and (not isinstance(provider, str)
            or PROVIDER_ALIASES.get(provider.strip().lower()) != OPERATING_PROVIDER):
        raise ModelError('운영 공급자는 GPT만 지원해. --provider gpt 또는 openai를 사용해 줘.',
                         kind='request_rejected')
