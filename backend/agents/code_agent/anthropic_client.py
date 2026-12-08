"""Anthropic(Claude) API를 `client.chat.completions.create(...)` 모양으로 감싸는 어댑터.

이 프로젝트의 모든 단계(추출·명세·작업 계획·코드 작성)는 OpenAI Chat Completions 형식으로 모델을 부른다.
이 어댑터는 같은 호출을 받아 Claude Messages API로 바꿔 보내고, 응답을 다시 같은 모양으로 돌려준다.
그래서 단계별 코드와 테스트를 고치지 않고 모델 공급자만 바꿀 수 있다.

변환 규칙
- system 메시지 → `system` 파라미터
- tools(function) → Claude tools(input_schema)
- response_format(json_schema) → `submit_<이름>` 도구를 하나 더 만들어 그 도구 호출로 최종 JSON을 받는다
- tool_choice는 API에 보내지 않는다 (일부 Claude 모델은 도구 호출 강제를 지원하지 않는다).
  대신 지시문으로 요청하고, 모델이 따르지 않으면 어댑터가 더 강하게 요청해 최대 2번 다시 부른다.
    · 함수 지정   → "먼저 <도구>를 호출하세요" (지정한 도구를 부를 때까지)
    · "none"      → 제출 도구만 열어 두고 "지금 제출하세요"
    · 그 외       → 시스템 지시로 "최종 결과는 제출 도구로", 텍스트만 오면 다시 요청
- 모델의 thinking 블록은 다음 호출에 그대로 돌려보낸다 (도구를 쓰는 대화에서 Claude가 요구함)
- 응답: 도구 호출은 tool_calls로, submit 도구 입력은 message.content(JSON 문자열)로 돌려준다
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace
from typing import Any

DEFAULT_MAX_TOKENS = 64000
MAX_NUDGES = 2  # 모델이 지시를 따르지 않을 때 다시 요청하는 최대 횟수
SUBMIT_DESCRIPTION = (
    "작업을 마쳤을 때 최종 결과를 이 도구의 입력으로 제출합니다. 다른 설명 없이 이 도구 호출로만 답하세요. "
    "각 필드는 문자열로 감싸지 말고 스키마의 JSON 타입 그대로 넣으세요."
)


def _submit_name(schema_name: str) -> str:
    return f"submit_{schema_name}"


def _thinking_setting() -> dict[str, Any] | None:
    """ANTHROPIC_THINKING: off → 생각 끔, 숫자(1024 이상) → 그 토큰까지만 생각, 비우면 모델 기본값."""
    v = os.environ.get("ANTHROPIC_THINKING", "").strip().lower()
    if v in ("off", "disabled", "0"):
        return {"type": "disabled"}
    if v.isdigit() and int(v) >= 1024:
        return {"type": "enabled", "budget_tokens": int(v)}
    return None


def _thinking_dict(b: Any) -> dict[str, Any]:
    if b.type == "redacted_thinking":
        return {"type": "redacted_thinking", "data": b.data}
    return {"type": "thinking", "thinking": b.thinking, "signature": b.signature}


def _fix_stringified(data: Any, schema: dict[str, Any]) -> Any:
    """모델이 객체·배열 필드를 JSON 문자열로 감싸 보냈다면 풀어 준다 (최상위 필드만)."""
    if not isinstance(data, dict):
        return data
    props = (schema or {}).get("properties", {})
    fixed = dict(data)
    for key, value in data.items():
        want = props.get(key, {})
        types = {want.get("type")} | {o.get("type") for o in want.get("anyOf", []) if isinstance(o, dict)}
        if isinstance(value, str) and ({"object", "array"} & types) and value.strip()[:1] in "{[":
            try:
                fixed[key] = json.loads(value)
            except json.JSONDecodeError:
                pass
    return fixed


def _append_text(messages: list[dict[str, Any]], text: str, index: int = -1) -> list[dict[str, Any]]:
    """index번째(기본: 마지막) 사용자 메시지 끝에 지시문을 덧붙인 복사본을 돌려준다."""
    msgs = [dict(m) for m in messages]
    last = msgs[index]
    blocks = [{"type": "text", "text": last["content"]}] if isinstance(last["content"], str) else list(last["content"])
    blocks.append({"type": "text", "text": text})
    last["content"] = blocks
    return msgs


class AnthropicChatAdapter:
    def __init__(self, client: Any = None, max_tokens: int | None = None):
        if client is None:
            from anthropic import Anthropic  # 지연 import: OpenAI만 쓸 때는 필요 없음

            client = Anthropic()  # ANTHROPIC_API_KEY 환경변수 사용
        self._client = client
        self._max_tokens = max_tokens or int(os.environ.get("ANTHROPIC_MAX_TOKENS", DEFAULT_MAX_TOKENS))
        self._thinking: dict[str, list[dict[str, Any]]] = {}  # 도구 호출 id → 그 응답의 thinking 블록
        # 첫 사용자 메시지에 붙인 "먼저 도구를 호출하세요" 지시문. thinking 서명은 앞선 내용이 바뀌면 거부되므로
        # 같은 대화의 이후 호출에도 첫 메시지를 똑같이 유지해야 한다.
        self._first_nudges: dict[str, str] = {}
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    # ---- 요청 변환 ----
    def _convert_messages(self, messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
        system_parts: list[str] = []
        out: list[dict[str, Any]] = []
        for m in messages:
            role = m["role"]
            if role == "system":
                system_parts.append(m["content"] or "")
            elif role == "user":
                out.append({"role": "user", "content": m["content"]})
            elif role == "assistant":
                blocks: list[dict[str, Any]] = []
                calls = m.get("tool_calls") or []
                for c in calls:  # thinking 블록은 항상 맨 앞
                    if c["id"] in self._thinking:
                        blocks += self._thinking[c["id"]]
                        break
                if m.get("content"):
                    blocks.append({"type": "text", "text": m["content"]})
                for c in calls:
                    blocks.append({
                        "type": "tool_use", "id": c["id"], "name": c["function"]["name"],
                        "input": json.loads(c["function"]["arguments"] or "{}"),
                    })
                out.append({"role": "assistant", "content": blocks or (m.get("content") or "")})
            elif role == "tool":
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"] or ""}
                prev = out[-1] if out else None
                if prev and prev["role"] == "user" and isinstance(prev["content"], list) and all(
                    b.get("type") == "tool_result" for b in prev["content"]
                ):
                    prev["content"].append(block)  # 한 번에 여러 도구 결과는 사용자 메시지 하나로 묶는다
                else:
                    out.append({"role": "user", "content": [block]})
            else:  # pragma: no cover
                raise ValueError(f"지원하지 않는 메시지 역할: {role}")
        return "\n\n".join(p for p in system_parts if p), out

    def _create(self, *, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
                tool_choice: Any = None, response_format: dict[str, Any] | None = None, **_ignored: Any) -> Any:
        system, converted = self._convert_messages(messages)
        real = [
            {"name": t["function"]["name"], "description": t["function"].get("description", ""),
             "input_schema": t["function"]["parameters"]}
            for t in tools or []
        ]
        submit = schema = None
        submit_tool = None
        if response_format:
            js = response_format["json_schema"]
            submit, schema = _submit_name(js["name"]), js["schema"]
            submit_tool = {"name": submit, "description": SUBMIT_DESCRIPTION, "input_schema": schema}
            system = (system + "\n\n" if system else "") + (
                f"작업을 마치면 최종 결과를 반드시 `{submit}` 도구로 제출하세요. 텍스트로 답하지 마세요."
            )

        forced = tool_choice["function"]["name"] if isinstance(tool_choice, dict) else None
        finalize = bool(submit) and (tool_choice == "none" or not real)  # 이제 제출만 해야 하는 호출
        # 도구 목록과 대화 앞부분은 호출마다 바뀌지 않게 한다 (thinking 서명이 앞선 내용에 묶여 있음)
        send_tools = real + ([submit_tool] if submit_tool else [])

        key = None
        if converted and converted[0]["role"] == "user":
            key = json.dumps(converted[0]["content"], ensure_ascii=False, sort_keys=True)
            if forced:
                self._first_nudges[key] = f"먼저 `{forced}` 도구를 호출해서 정보를 얻은 뒤에 이어서 진행하세요."
            if key in self._first_nudges:
                converted = _append_text(converted, self._first_nudges[key], 0)
        nudge = None
        if forced:
            nudge = self._first_nudges.get(key)  # 이미 첫 메시지에 들어 있다 (다시 요청할 때만 한 번 더 쓴다)
        elif finalize:
            nudge = f"다른 도구는 더 쓰지 말고, 지금 `{submit}` 도구를 호출해 최종 결과를 제출하세요."

        def request(msgs: list[dict[str, Any]]) -> Any:
            kwargs: dict[str, Any] = {"model": model, "max_tokens": self._max_tokens, "messages": msgs}
            if system:
                kwargs["system"] = system
            if send_tools:
                kwargs["tools"] = send_tools  # tool_choice는 보내지 않는다 (모델에 따라 미지원)
            thinking = _thinking_setting()
            if thinking:
                kwargs["thinking"] = thinking
            msgs_api = self._client.messages
            if hasattr(msgs_api, "stream"):
                # 긴 응답은 스트리밍으로 받아야 한다 (max_tokens가 크면 일반 요청은 SDK가 거부한다)
                with msgs_api.stream(**kwargs) as stream:
                    return stream.get_final_message()
            return msgs_api.create(**kwargs)

        def satisfied(resp: Any) -> bool:
            uses = [b for b in resp.content if b.type == "tool_use"]
            if resp.stop_reason == "max_tokens":
                return True  # 잘림은 다시 요청해도 소용없으니 그대로 올려 보낸다
            if forced:
                return any(u.name == forced for u in uses)
            if finalize:
                return any(u.name == submit for u in uses)
            return bool(uses) or not submit  # 응답 형식이 있으면 텍스트만 오는 것은 불충분

        resp = request(_append_text(converted, nudge) if finalize and nudge else converted)
        for _ in range(MAX_NUDGES):
            if satisfied(resp):
                break
            again = nudge or f"텍스트로 답하지 말고 `{submit}` 도구(또는 필요한 다른 도구)를 호출해서 답하세요."
            resp = request(_append_text(converted, "[다시 요청] " + again))
        return self._to_openai(resp, submit, schema, finalize)

    # ---- 응답 변환 ----
    def _to_openai(self, resp: Any, submit: str | None, schema: dict[str, Any] | None, finalize: bool) -> Any:
        if resp.stop_reason == "max_tokens":
            from extractor import ExtractionError  # 지연 import (순환 방지)

            usage = getattr(resp, "usage", None)
            made = getattr(usage, "output_tokens", None)
            think = sum(len(b.thinking) for b in resp.content if b.type == "thinking")
            raise ExtractionError(
                f"응답이 길이 제한({self._max_tokens}토큰)으로 잘렸습니다. 생성된 토큰 {made}, 그중 생각 {think}자. "
                "생각이 길면 .env에 ANTHROPIC_THINKING=off(또는 4000 같은 숫자)를, 결과 자체가 길면 ANTHROPIC_MAX_TOKENS를 늘리세요."
            )
        texts = [b.text for b in resp.content if b.type == "text"]
        uses = [b for b in resp.content if b.type == "tool_use"]
        real = [] if finalize else [u for u in uses if u.name != submit]
        submitted = [u for u in uses if u.name == submit]
        refusal = "응답이 안전 정책에 따라 거부되었습니다." if resp.stop_reason == "refusal" else None
        finish = "length" if resp.stop_reason == "max_tokens" else "stop"
        tool_calls = None
        if real:  # 아직 도구를 더 써야 한다: submit이 함께 와도 도구 결과를 받기 전이라 무시한다
            tool_calls = [
                SimpleNamespace(id=u.id, type="function",
                                function=SimpleNamespace(name=u.name, arguments=json.dumps(u.input, ensure_ascii=False)))
                for u in real
            ]
            thinking = [_thinking_dict(b) for b in resp.content if b.type in ("thinking", "redacted_thinking")]
            if thinking:
                self._thinking[tool_calls[0].id] = thinking
            content = "".join(texts) or None
            finish = "tool_calls"
        elif submitted:
            content = json.dumps(_fix_stringified(submitted[0].input, schema or {}), ensure_ascii=False)
        else:
            content = "".join(texts)
        message = SimpleNamespace(content=content, refusal=refusal, tool_calls=tool_calls)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish)])


def make_anthropic_client() -> AnthropicChatAdapter:
    return AnthropicChatAdapter()
