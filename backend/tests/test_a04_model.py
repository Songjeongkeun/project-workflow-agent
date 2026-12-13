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


def test_gemini_client_retries_busy_errors(monkeypatch):
    """Gemini가 붐빔(503)을 돌려주면 실패하지 않고 다시 보낸다. 실제 google-genai 클라이언트를 로컬 가짜 서버에 붙여 확인한다."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from google import genai

    answers = [503, 503, 200]
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            code = answers.pop(0)
            seen.append(code)
            body = ({"candidates": [{"content": {"parts": [{"text": "ok"}], "role": "model"}, "finishReason": "STOP"}],
                     "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1}} if code == 200
                    else {"error": {"code": code, "message": "high demand", "status": "UNAVAILABLE"}})
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    real_client = genai.Client
    monkeypatch.setattr(config, "A04_PROVIDER", "google_genai")
    monkeypatch.setenv("GOOGLE_API_KEY", "test")
    monkeypatch.setenv("GOOGLE_MODEL", "gemini-test")
    monkeypatch.delenv("ORBIT_A04_MODEL", raising=False)
    monkeypatch.setitem(a04_tester.GEMINI_RETRY, "initial_delay", 0.01)
    monkeypatch.setitem(a04_tester.GEMINI_RETRY, "max_delay", 0.05)

    def client(**kw):
        kw["http_options"].base_url = f"http://127.0.0.1:{server.server_port}/"
        return real_client(**kw)

    monkeypatch.setattr(genai, "Client", client)
    try:
        assert a04_tester._Model()("질문") == "ok"
    finally:
        server.shutdown()
    assert seen == [503, 503, 200]
