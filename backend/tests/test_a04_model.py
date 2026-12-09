"""A04 모델 선택 (ORBIT_A04_PROVIDER). 실제 API는 부르지 않는다."""

from types import SimpleNamespace

import pytest

import config
from agents import a04_tester


class _FakeModels:
    def __init__(self, resp):
        self.resp, self.calls = resp, []

    def generate_content(self, *, model, contents, config):
        self.calls.append((model, contents, config.max_output_tokens))
        return self.resp


def _gemini_resp(text="```python\nok\n```", finish="STOP"):
    return SimpleNamespace(
        text=text,
        candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name=finish))],
        prompt_feedback=None,
        usage_metadata=SimpleNamespace(prompt_token_count=10, candidates_token_count=3, thoughts_token_count=2),
    )


@pytest.fixture
def gemini(monkeypatch):
    from google import genai

    monkeypatch.setattr(config, "A04_PROVIDER", "google_genai")
    monkeypatch.setenv("GOOGLE_API_KEY", "test")
    monkeypatch.setenv("GOOGLE_MODEL", "gemini-test")
    monkeypatch.delenv("ORBIT_A04_MODEL", raising=False)
    fake = _FakeModels(_gemini_resp())
    monkeypatch.setattr(genai, "Client", lambda **kw: SimpleNamespace(models=fake))
    return fake


def test_gemini_answers_and_counts_tokens(gemini):
    model = a04_tester._Model()
    assert model("질문") == "ok"  # 감싼 코드 블록은 벗긴다
    assert gemini.calls == [("gemini-test", "질문", a04_tester.MAX_TOKENS)]
    assert model.usage == {"input_tokens": 10, "output_tokens": 5}  # 생각 토큰도 출력에 넣는다


def test_gemini_cut_off_response_fails(gemini):
    gemini.resp = _gemini_resp(finish="MAX_TOKENS")
    with pytest.raises(Exception, match="길이 한도"):
        a04_tester._Model()("질문")


def test_gemini_needs_key_and_model(gemini, monkeypatch):
    monkeypatch.delenv("GOOGLE_MODEL")
    with pytest.raises(Exception, match="GOOGLE_MODEL"):
        a04_tester._Model()


def test_unknown_provider_fails(monkeypatch):
    monkeypatch.setattr(config, "A04_PROVIDER", "gpt")
    with pytest.raises(Exception, match="ORBIT_A04_PROVIDER"):
        a04_tester._Model()
