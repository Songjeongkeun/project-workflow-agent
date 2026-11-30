"""Anthropic 어댑터 테스트 (가짜 Claude 클라이언트). 실행: python tests/test_anthropic.py"""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_loop import Tool, run_with_tools  # noqa: E402
from anthropic_client import AnthropicChatAdapter  # noqa: E402
from extractor import ExtractionError, default_model, provider, run_structured  # noqa: E402
from pydantic import BaseModel  # noqa: E402


class Result(BaseModel):
    summary: str | None = None
    items: list[str] = []


def text(t):
    return SimpleNamespace(type="text", text=t)


def use(name, inp, uid="tu_1"):
    return SimpleNamespace(type="tool_use", id=uid, name=name, input=inp)


class FakeAnthropic:
    """anthropic.Anthropic().messages.create 만 흉내 낸다. 호출 인자를 기록하고 준비된 응답을 순서대로 돌려준다."""

    def __init__(self, *responses, stop_reason="tool_use"):
        self.calls, self._responses, self._stop = [], list(responses), stop_reason
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.calls.append(json.loads(json.dumps(kw, ensure_ascii=False, default=str)))  # 시점 복사
        content = self._responses.pop(0)
        stop = "end_turn" if all(b.type == "text" for b in content) else self._stop
        return SimpleNamespace(content=content, stop_reason=stop)


def adapter(fake):
    return AnthropicChatAdapter(client=fake, max_tokens=1000)


def test_structured_goes_through_forced_submit_tool():
    fake = FakeAnthropic([use("submit_result", {"summary": "요약", "items": ["a"]})])
    out = run_structured("시스템 규칙", "사용자 입력", Result, "result", client=adapter(fake), model="claude-x")
    assert out == {"summary": "요약", "items": ["a"]}
    call = fake.calls[0]
    assert call["model"] == "claude-x" and call["max_tokens"] == 1000
    assert call["system"].startswith("시스템 규칙")                          # system 메시지는 별도 파라미터
    assert call["messages"][0]["role"] == "user" and call["messages"][0]["content"][0]["text"] == "사용자 입력"
    assert "tool_choice" not in call                                         # 일부 모델은 강제 지정을 지원하지 않아 보내지 않는다
    assert [t["name"] for t in call["tools"]] == ["submit_result"] and "properties" in call["tools"][0]["input_schema"]
    assert "submit_result" in call["system"]                                 # 제출 도구로 답하라는 지시는 시스템에


def lookup_tool():
    return Tool("lookup", "규칙 조회", {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
                lambda a: f"규칙:{a['q']}")


def test_tool_loop_end_to_end():
    fake = FakeAnthropic(
        [text("확인할게요"), use("lookup", {"q": "x"}, "tu_1")],                      # 1) 첫 호출은 지정한 도구를 부른다
        [use("submit_result", {"summary": "끝", "items": []}, "tu_2")],                # 2) 결과를 받고 제출
    )
    trace = []
    out = run_with_tools("규칙", "입력", Result, "result", [lookup_tool()], force_first="lookup",
                         client=adapter(fake), model="m", trace=trace)
    assert out["summary"] == "끝"
    assert trace == [{"tool": "lookup", "arguments": {"q": "x"}, "result": "규칙:x", "ok": True}]
    first, second = fake.calls
    assert "tool_choice" not in first and "tool_choice" not in second
    assert "`lookup`" in first["messages"][0]["content"][-1]["text"]               # force_first는 지시문으로 요청
    assert second["messages"][0] == first["messages"][0]                             # 대화 앞부분은 호출마다 같아야 함 (thinking 서명)
    assert [t["name"] for t in first["tools"]] == ["lookup", "submit_result"]
    assert [t["name"] for t in second["tools"]] == ["lookup", "submit_result"]
    # 도구 호출과 결과가 Claude 형식(tool_use / tool_result)으로 이어진다
    assistant, user = second["messages"][1], second["messages"][2]
    assert assistant["role"] == "assistant" and assistant["content"][0] == {"type": "text", "text": "확인할게요"}
    assert assistant["content"][1]["type"] == "tool_use" and assistant["content"][1]["input"] == {"q": "x"}
    assert user == {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "규칙:x"}]}


def test_parallel_tool_results_are_merged_into_one_user_message():
    fake = FakeAnthropic(
        [use("lookup", {"q": "a"}, "t1"), use("lookup", {"q": "b"}, "t2")],
        [use("submit_result", {"summary": "ok", "items": []})],
    )
    run_with_tools("s", "u", Result, "result", [lookup_tool()], client=adapter(fake), model="m")
    results = fake.calls[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["t1", "t2"]


def test_round_limit_forces_submit():
    fake = FakeAnthropic(
        [use("lookup", {"q": "a"}, "t1")],
        [use("submit_result", {"summary": "마지막", "items": []})],
    )
    out = run_with_tools("s", "u", Result, "result", [lookup_tool()], max_rounds=1, client=adapter(fake), model="m")
    assert out["summary"] == "마지막"
    last = fake.calls[1]
    assert [t["name"] for t in last["tools"]] == ["lookup", "submit_result"]          # 도구 목록은 그대로 두고 지시문으로 제출을 요청
    assert "submit_result" in last["messages"][-1]["content"][-1]["text"]


def test_stringified_nested_fields_are_unwrapped():
    fake = FakeAnthropic([use("submit_result", {"summary": "s", "items": '["a", "b"]'})])
    out = run_structured("s", "u", Result, "result", client=adapter(fake), model="m")
    assert out["items"] == ["a", "b"]


def test_truncated_and_missing_submit_are_errors():
    cut = FakeAnthropic([use("submit_result", {"summary": "잘림"})], stop_reason="max_tokens")
    for fake in (cut, FakeAnthropic([text("JSON이 아닌 말")], [text("JSON이 아닌 말")], [text("JSON이 아닌 말")])):  # 잘림 / 두 번 다시 요청해도 텍스트만
        try:
            run_structured("s", "u", Result, "result", client=adapter(fake), model="m")
        except ExtractionError:
            continue
        raise AssertionError("ExtractionError 기대")


def test_text_only_answer_is_retried_then_accepted():
    fake = FakeAnthropic([text("그냥 말로 답함")], [use("submit_result", {"summary": "재시도 성공", "items": []})])
    out = run_structured("s", "u", Result, "result", client=adapter(fake), model="m")
    assert out["summary"] == "재시도 성공" and len(fake.calls) == 2
    assert "[다시 요청]" in fake.calls[1]["messages"][-1]["content"][-1]["text"]


def test_forced_tool_not_called_is_retried_then_gives_up():
    wrong = [use("submit_result", {"summary": "도구 없이 제출"})]   # lookup을 건너뛰고 바로 제출 (force_first 위반)
    fake = FakeAnthropic(wrong, wrong, wrong)
    out = run_with_tools("s", "u", Result, "result", [lookup_tool()], force_first="lookup", client=adapter(fake), model="m")
    assert len(fake.calls) == 3 and out["summary"] == "도구 없이 제출"   # 2번 다시 요청한 뒤에도 안 되면 받은 그대로 올림


def test_thinking_blocks_are_passed_back_with_tool_results():
    think = SimpleNamespace(type="thinking", thinking="생각", signature="sig1")
    fake = FakeAnthropic(
        [think, use("lookup", {"q": "x"}, "tu_1")],
        [use("submit_result", {"summary": "ok", "items": []})],
    )
    run_with_tools("s", "u", Result, "result", [lookup_tool()], client=adapter(fake), model="m")
    assistant = fake.calls[1]["messages"][1]["content"]
    assert assistant[0] == {"type": "thinking", "thinking": "생각", "signature": "sig1"}  # 맨 앞에 그대로
    assert assistant[1]["type"] == "tool_use"


def test_streaming_is_used_when_available():
    """긴 응답(max_tokens가 큼)은 스트리밍으로 받는다. stream이 있으면 create를 부르지 않는다."""
    class Stream:
        def __init__(self, resp): self.resp = resp
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get_final_message(self): return self.resp

    resp = SimpleNamespace(content=[use("submit_result", {"summary": "스트림", "items": []})], stop_reason="tool_use")
    calls = []

    def stream(**kw):
        calls.append(kw)
        return Stream(resp)

    def create(**kw):
        raise AssertionError("create를 부르면 안 됨")

    client = SimpleNamespace(messages=SimpleNamespace(stream=stream, create=create))
    out = run_structured("s", "u", Result, "result", client=AnthropicChatAdapter(client=client), model="m")
    assert out["summary"] == "스트림" and calls[0]["max_tokens"] == 64000


def test_truncation_message_has_diagnostics_and_thinking_setting():
    think = SimpleNamespace(type="thinking", thinking="가" * 120, signature="s")
    cut = SimpleNamespace(content=[think], stop_reason="max_tokens", usage=SimpleNamespace(output_tokens=1234))
    fake = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: cut))
    try:
        run_structured("s", "u", Result, "result", client=AnthropicChatAdapter(client=fake, max_tokens=999), model="m")
    except ExtractionError as e:
        msg = str(e)
        assert "999" in msg and "1234" in msg and "120자" in msg and "ANTHROPIC_THINKING" in msg
    else:
        raise AssertionError("ExtractionError 기대")
    keep = os.environ.pop("ANTHROPIC_THINKING", None)
    try:
        for value, want in (("off", {"type": "disabled"}), ("4000", {"type": "enabled", "budget_tokens": 4000}), ("", None)):
            os.environ["ANTHROPIC_THINKING"] = value
            f = FakeAnthropic([use("submit_result", {"summary": "s", "items": []})])
            run_structured("s", "u", Result, "result", client=adapter(f), model="m")
            assert f.calls[0].get("thinking") == want
    finally:
        os.environ.pop("ANTHROPIC_THINKING", None)
        if keep is not None:
            os.environ["ANTHROPIC_THINKING"] = keep


def test_provider_selection():
    keep = {k: os.environ.pop(k, None) for k in ("LLM_PROVIDER", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "OPENAI_MODEL")}
    try:
        assert provider() == "openai"
        os.environ["ANTHROPIC_API_KEY"] = "k"
        assert provider() == "anthropic" and default_model() == "claude-sonnet-5-5"
        os.environ["ANTHROPIC_MODEL"] = "claude-opus-5-5"
        assert default_model() == "claude-opus-5-5"
        os.environ["LLM_PROVIDER"] = "openai"
        os.environ["OPENAI_MODEL"] = "gpt-x"
        assert provider() == "openai" and default_model() == "gpt-x"      # 명시하면 키가 있어도 OpenAI
    finally:
        for k in ("LLM_PROVIDER", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "OPENAI_MODEL"):
            os.environ.pop(k, None)
            if keep[k] is not None:
                os.environ[k] = keep[k]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
