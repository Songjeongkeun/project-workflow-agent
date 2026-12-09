# 타입 힌트 평가 지연. 타입 힌트를 함수 정의 시 즉시 평가하지 않고 나중에 처리
from __future__ import annotations

import json
import os
import queue
import subprocess # 외부 프로세스 실행
# 멀티스레딩. 서버 응답을 별도 스레드에서 읽어 프로그램이 멈추지 않도록 처리
import threading
import time
from urllib.parse import urlsplit
from pathlib import Path
from datetime import datetime, timezone
from uuid import uuid4
from typing import Any # 타입 힌트. 데이터 타입 표현


def _read_lines(stream, out: queue.Queue, label: str):
    """
    App Server 프로세스의 출력 스트림을 읽어 이벤트 큐에 전달
    """
    try:
        for line in stream:
            line = line.strip()
            if line:
                out.put((label, line))
    finally:
        out.put((label, None))


def _server_request(msg: dict[str, Any]) -> dict[str, Any]:
    """
    자동 QA에서는 별도 승인 및 사용자 입력 요청을 거절
    """
    method = msg.get("method", "")
    if method == "mcpServer/elicitation/request":
        print("[MCP 추가 승인 요청 거절]")
        return {"action": "decline", "content": None}
    if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
        print("[명령/파일 변경 승인 거절]")
        return {"decision": "decline"}
    raise RuntimeError(f"지원되지 않는 서버 요청: {method}")


def _parse_json_output(raw: str) -> dict[str, Any]:
    """
    Codex의 최종 텍스트 응답을 JSON 객체로 반환
    """
    raw = raw.strip()
    if raw.startswith("```"):
        # 응답이 Markdown 코드 블록으로 감싸져 있으면 제거
        parts = raw.split("\n", 1)
        if len(parts) == 2:
            raw = parts[1]
        raw = raw.rsplit("```", 1)[0].strip()
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Codex 응답은 JSON 객체여야 합니다.")
    return value


def _playwright_record(item: dict[str, Any], params: dict[str, Any], sequence: int) -> dict[str, Any]:
    """
    실제 MCP 완료 이벤트에서 호출 기록을 생성
    """
    result = item.get("result")
    content = result.get("content", []) if isinstance(result, dict) else []
    texts = [part.get("text", "") for part in content
            if isinstance(part, dict) and part.get("type") == "text"] if isinstance(content, list) else []
    tool_error = isinstance(result, dict) and (
        result.get("isError") is True or result.get("is_error") is True
    )
    text_error = any(isinstance(text, str) and text.lstrip().startswith("### Error") for text in texts)
    success = item.get("status") == "completed" and not item.get("error") and not tool_error and not text_error
    return {
        "evidence_id": f"PW-{sequence:04d}",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "item_id": item.get("id"),
        "turn_id": params.get("turnId"),
        "tool": item.get("tool"),
        "status": item.get("status"),
        "success": success,
        # 원본 입력 및 화면 데이터에는 민감한 정보가 있을 수 있다.
        # 전체 이미지/base64는 저장하지 않고 관찰 텍스트만 제한하여 기록한다.
        "arguments": json.dumps(item.get("arguments"), ensure_ascii=False)[:4000],
        "observation": "\n".join(str(text) for text in texts),
        "error": json.dumps(item.get("error"), ensure_ascii=False)[:2000] if item.get("error") else None,
    }


def _append_record(path: Path, record: dict[str, Any]) -> None:
    """
    호출 완료 즉시 기록하여 타임아웃이나 중단에도 이전 기록을 보존
    """
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def run_codex_with_approvals(
    prompt: str,
    output_schema: dict[str, Any],
    cwd: str | Path,
    timeout: int = 900,
    *,
    evidence_path: str | Path | None = None,
    evidence_records: list[dict[str, Any]] | None = None,
    use_playwright: bool = True,
    target_url: str | None = None
) -> dict[str, Any]:
    """
    Codex App Server를 실행하고 Playwright MCP 작업 결과를 반환
    """
    cwd = str(Path(cwd).resolve())

    if use_playwright:
        if evidence_path is None:
            evidence_path = (
                Path(__file__).resolve().parent
                / "outputs"
                / "tool_logs"
                / f"playwright_{uuid4().hex}.jsonl"
            )

        evidence_path = Path(evidence_path).resolve()
        evidence_path.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        with evidence_path.open("x", encoding="utf-8"):
            pass    
    command = [
        "codex.cmd" if os.name == "nt" else "codex",
        "app-server",
        "--stdio"
    ]
    command += [
        "-c",
        "mcp_servers.figma.enabled=false"
    ]

    if use_playwright:
        mcp_command = "cmd.exe" if os.name == "nt" else "npx"
        mcp_args = (["/d", "/c", "npx"] if os.name == "nt" else []) + [
            "-y", "@playwright/mcp@latest", "--isolated", "--headless"
        ]

        if target_url:
            parsed = urlsplit(target_url)
            target_origin = f"{parsed.scheme}://{parsed.netloc}"
            mcp_args += ["--allowed-origins", target_origin]

        command += [
            "-c",
            "mcp_servers.playwright.enabled=true",
            "-c",
            f"mcp_servers.playwright.command={json.dumps(mcp_command)}",
            "-c",
            f"mcp_servers.playwright.args={json.dumps(mcp_args)}",
            "-c",
            "mcp_servers.playwright.startup_timeout_sec=60",
            "-c",
            'mcp_servers.playwright.default_tools_approval_mode="approve"',
            "-c",
            'mcp_servers.playwright.disabled_tools=["browser_run_code_unsafe","browser_file_upload"]'
        ]

        for tool in (
            "browser_navigate",
            "browser_snapshot",
            "browser_type",
            "browser_click",
            "browser_press_key",
            "browser_fill_form",
            "browser_wait_for",
            "browser_close",
            "browser_handle_dialog"
        ):
            command += [
                "-c",
                f'mcp_servers.playwright.tools.{tool}.approval_mode="approve"'
            ]
    else:
        command += [
            "-c",
            "mcp_servers.playwright.enabled=false"
        ]
    
    proc = subprocess.Popen(
        command,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        text=True,
        bufsize=1,
    )
    events: queue.Queue = queue.Queue()
    threading.Thread(target=_read_lines, args=(proc.stdout, events, "stdout"), daemon=True).start()
    threading.Thread(target=_read_lines, args=(proc.stderr, events, "stderr"), daemon=True).start()
    next_id = 0
    pending: dict[int, dict[str, Any]] = {}
    messages: list[str] = []
    completed_turns: list[dict] = []
    mcp_states: dict[tuple, dict] = {}
    playwright_calls = 0
    playwright_sequence = 0
    seen_items: set[tuple] = set()
    playwright_errors: list[str] = []
    deadline = time.monotonic() + timeout

    def send(data: dict[str, Any]):
        """
        Python에서 Codex App Server로 JSON-RPC 메세지 전송
        전달 받은 데이터를 JSON 문자열로 직렬화하여,
        App Server 프로세스의 표준 입력(stdin)에 기록
        """
        if proc.poll() is not None:
            raise RuntimeError(f"Codex App Server 종료됨: {proc.returncode}")
        proc.stdin.write(json.dumps(data, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def poll_event() -> dict[str, Any]:
        """
        Codex App Server에서 발생한 이벤트를 수신하고 처리
        이벤트 큐를 확인하여 JSON-RPC 응답, 승인 요청, MCP 도구 실행 결과 및 작업 완료 이벤트를 구분
        """
        nonlocal playwright_calls, playwright_sequence
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Codex App Server 제한 시간 {timeout}초 초과")
            try:
                source, line = events.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                if proc.poll() is not None:
                    raise RuntimeError(f"Codex App Server 비정상 종료: {proc.returncode}")
                continue
            if line is None:
                if source == "stdout":
                    raise RuntimeError("Codex App Server stdout 연결 종료")
                continue
            if source == "stderr":
                print("[Codex 진단]", line[:600])
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                print("[Codex 비JSON 출력]", line[:300])
                continue
            if not isinstance(event, dict):
                continue
            if "method" in event and "id" in event:
                try:
                    result = _server_request(event)
                except Exception as exc:
                    send({"id": event["id"], "error": {"code": -32603, "message": str(exc)}})
                    raise
                send({"id": event["id"], "result": result})
                continue
            if "id" in event and ("result" in event or "error" in event):
                pending[event["id"]] = event
                return {"_response_received": event["id"]}
            method = event.get("method")
            params = event.get("params") or {}
            if method and method.startswith("mcpServer/startupStatus"):
                # print("[MCP 시작 상태]", json.dumps(params, ensure_ascii=False)[:2000])
                mcp_states[(params.get("threadId"), params.get("name"))] = params
                return {"_mcp_startup": params}
            if method == "item/completed":
                item = params.get("item") or {}
                if item.get("type") == "agentMessage" and item.get("text"):
                    messages.append(item["text"])
                if item.get("type") == "mcpToolCall":
                    print("[MCP 도구]", item.get("server", ""), item.get("tool", ""), item.get("status", ""))
                    if use_playwright and item.get("server") == "playwright":
                        key = (params.get("turnId"), item.get("id"))
                        if item.get("id") and key in seen_items:
                            continue
                        if item.get("id"):
                            seen_items.add(key)
                        playwright_sequence += 1
                        record = _playwright_record(item, params, playwright_sequence)
                        _append_record(evidence_path, record)
                        if evidence_records is not None:
                            evidence_records.append(record)
                        if record["success"]:
                            playwright_calls += 1
                        else:
                            detail = record["error"] or record["observation"] or str(record["status"])
                            playwright_errors.append(detail)
                            print("[Playwright 실패 상세]", detail[:4000])
                            if "modal state" in detail.lower():
                                print("[모달 처리 필요] browser_handle_dialog 호출 후 검사를 재개하세요.")
            elif method == "turn/completed":
                completed_turns.append(params)
                return {"_turn_completed": params}
            elif method == "error":
                print("[Codex 오류]", json.dumps(params, ensure_ascii=False)[:1600])

    def call(method: str, params: dict[str, Any]) -> Any:
        """
        Codex App Server에 JSON-RPC 요청을 보내고 응답 반환
        요청마다 고유한 ID를 생성하고, 해당 ID에 대응하는 서버 응답이 도착할 때까지 대기
        """
        nonlocal next_id
        next_id += 1
        rid = next_id
        send({"id": rid, "method": method, "params": params})
        while rid not in pending:
            event = poll_event()
            if "_turn_completed" in event and method != "turn/start":
                raise RuntimeError(f"{method} 응답 전 turn/completed 수신")
        reply = pending.pop(rid)
        if "error" in reply:
            raise RuntimeError(f"{method}: {json.dumps(reply['error'], ensure_ascii=False)}")
        return reply.get("result")

    try:
        print("[Codex App Server 시작]")
        call("initialize", {
            "clientInfo": {"name": "exploratory_qa", "title": "A04 Exploratory QA", "version": "1.0.0"},
        })
        send({"method": "initialized", "params": {}})
        thread_resp = call("thread/start", {
            "cwd": cwd,
            "approvalPolicy": "never",
            "sandbox": "read-only",
        })
        thread_id = (thread_resp.get("thread") or {}).get("id")
        if not thread_id:
            raise RuntimeError(f"thread/start의 thread.id 누락: {thread_resp}")

        if use_playwright:
            print("[Playwright MCP 준비 대기]")

            while True:
                state = mcp_states.get((thread_id, "playwright"), {})

                if state.get("status") == "ready":
                    break
                if state.get("status") in (
                    "failed",
                    "cancelled"
                ):
                    raise RuntimeError(f"Playwright MCP 시작 실패: {state}")
                poll_event()
            print("[Playwright MCP 준비 완료]")

        turn_resp = call("turn/start", {
            "threadId": thread_id,
            "input": [{"type": "text", "text": prompt}],
            "approvalPolicy": "never",
            "outputSchema": output_schema,
        })
        print("[QA 작업 진행 중]")
        turn_id = (turn_resp.get("turn") or {}).get("id")
        if not turn_id:
            raise RuntimeError("turn/start 결과에 turn.id가 없습니다.")
        while True:
            match = next((e for e in completed_turns if (e.get("turn") or {}).get("id") == turn_id), None)
            if match is None:
                poll_event()
                continue
            state = match["turn"]
            if state.get("status") != "completed":
                raise RuntimeError(f"Codex 작업 실패: {json.dumps(state.get('error') or state, ensure_ascii=False)[:1600]}")
            break
        print(f"[Playwright 호출 요약] 성공 {playwright_calls}건 / 실패 {len(playwright_errors)}건")
        if use_playwright and playwright_calls == 0:
            print("[Codex 최종 응답]", messages[-1] if messages else "응답 없음")
            raise RuntimeError("성공한 Playwright MCP 호출 없음: " + (playwright_errors[-1][:2000] if playwright_errors else "도구 호출 기록 없음"))
        if not messages:
            raise RuntimeError("Codex의 최종 agentMessage가 없습니다.")
        try:
            return _parse_json_output(messages[-1])
        except (ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"최종 응답이 JSON이 아닙니다: {messages[-1][:1000]}") from exc
    finally:
        # 먼저 stdin을 닫아 정상 종료를 유도하고, Windows에서는 남은 프로세스 트리를 정리
        if proc.stdin:
            try:
                proc.stdin.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                try:
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                capture_output=True, timeout=10)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            if proc.poll() is None:
                proc.kill()
            proc.wait()