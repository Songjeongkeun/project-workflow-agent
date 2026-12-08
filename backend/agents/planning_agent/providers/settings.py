# 운영 공급자와 실험용 공급자 별칭을 관리한다.
import os

from core.model_runtime import ModelError

OPERATING_PROVIDER = 'gpt'
PROVIDER_ALIASES = {
    'claude': 'claude', 'anthropic': 'claude',
    'gemini': 'gemini', 'google': 'gemini',
    'gpt': OPERATING_PROVIDER, 'openai': OPERATING_PROVIDER,
}

def selected_provider(provider: str | None = None) -> str:
    """Resolve the legacy provider setting for comparison experiments."""
    name = (provider if provider is not None else os.getenv('LLM_PROVIDER', '')).strip().lower()
    if not name:
        name = 'claude'
    if name in PROVIDER_ALIASES:
        return PROVIDER_ALIASES[name]
    # 미구현 모델을 조용히 Claude로 바꾸거나 검증 없는 실행기로 대체하지 않는다.
    raise ModelError(f'아직 연결되지 않은 모델 공급자: {name}', kind='request_rejected')


def validate_operating_provider(provider: str | None) -> None:
    if provider is not None and PROVIDER_ALIASES.get(provider.strip().lower()) != OPERATING_PROVIDER:
        raise ModelError('운영 모드는 GPT-6 Luna로 고정돼 있어. 모델 비교에는 experiment.py를 사용해 줘.',
                         kind='request_rejected')
