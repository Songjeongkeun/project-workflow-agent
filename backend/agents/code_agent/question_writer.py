"""기획서의 빈 항목을 사람이 알아듣는 질문으로 바꾼다.

LLM이 기획서 내용(기능 이름, 지표 이름 등)을 보고 자연스러운 한국어 질문을 쓴다. 같은 맥락의 빈칸(예: 한 지표의 목표값·측정 방법)은 한 질문으로 묶는다.
LLM 호출이 실패하거나 일부 항목을 빠뜨리면 코드가 만든 기본 질문(항목 이름 + 맥락)으로 채운다.
"""
from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict

from extractor import ExtractionError, run_structured
from plan_patch import parse_path


class AskItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paths: list[str]
    question: str


class QuestionSet(BaseModel):
    model_config = ConfigDict(extra="forbid")
    questions: list[AskItem]


QUESTION_SYSTEM_PROMPT = """\
당신은 기획서의 빈칸을 채우기 위해 사용자에게 질문하는 친절한 기획 도우미입니다.
결과는 지정된 JSON 스키마의 JSON 객체 하나로만 응답하세요.

입력: <planning_doc>(지금까지의 기획서), <empty_paths>(비어 있는 항목의 경로 목록)

규칙
1. 질문은 사용자가 경로나 영어 항목 이름을 몰라도 답할 수 있게, 일상적인 한국어 존댓말로 씁니다. 경로(overview.team_name 같은 글자)를 질문에 쓰지 않습니다.
2. 기획서에 이미 있는 이름(기능 이름, 지표 이름 등)을 넣어 어떤 것을 묻는지 분명하게 합니다.
   예: "‘예약 현황 조회’ 지표의 목표값은 얼마로 할까요? (예: 문의 건수 30% 감소)"
3. 같은 대상의 빈칸(한 지표의 목표값과 측정 방법, 한 기능의 설명과 완료 기준 등)은 한 질문으로 묶고, 그 질문이 다루는 모든 경로를 paths에 넣습니다.
4. 답하기 쉽도록 예시를 한 가지 붙이되, 사용자가 말하지 않은 값을 정해서 제안하지는 않습니다. 질문은 두 문장 이내로 짧게 씁니다.
5. empty_paths에 없는 경로를 만들지 않고, 모든 경로가 어느 질문에든 한 번씩 들어가게 합니다.
6. 모르면 "아직 미정"이라고 답해도 된다는 말은 첫 질문에만 한 번 덧붙입니다.
"""

LABELS = {
    "project_name": "프로젝트 이름", "project_type": "프로젝트 종류", "team_name": "팀 이름", "team_members": "팀원",
    "written_on": "작성일", "summary": "한 줄 요약", "target_users": "주요 사용자", "usage_context": "사용 상황",
    "current_method": "지금 쓰는 방법", "pain_points": "불편한 점", "expected_change": "기대하는 변화",
    "name": "이름", "current_value": "현재 값", "target_value": "목표 값", "measurement_method": "측정 방법",
    "measurement_timing": "측정 시점", "behavior_and_value": "동작과 가치", "priority": "우선순위",
    "included_in_release": "이번 출시 포함 여부", "completion_criteria": "완료 기준", "technology": "사용 기술",
    "reason": "선택 이유", "area": "영역", "flow": "전체 흐름", "displayed_information": "보여 줄 정보",
    "user_action": "사용자 행동", "next_screen": "다음 화면", "condition": "상황", "system_response": "시스템 반응",
    "user_guidance": "사용자 안내", "recovery": "복구 방법", "stage": "단계", "schedule": "일정", "owner": "담당자",
    "deliverable": "산출물", "purpose": "용도", "source": "출처", "format_and_structure": "형식", "required": "필수 여부",
    "access_install_and_run": "접속·설치·실행 방법", "eligibility_and_permissions": "이용 대상과 권한",
}


def _context(plan: dict[str, Any], tokens: list[str | int]) -> str:
    """경로의 부모 항목에서 사람이 알아볼 이름(기능 이름, 지표 이름 등)을 찾는다."""
    node: Any = plan
    best = ""
    for t in tokens[:-1]:
        try:
            node = node[t]
        except (KeyError, IndexError, TypeError):
            break
        if isinstance(node, dict):
            for key in ("name", "screen_or_step", "stage", "condition", "area"):
                if node.get(key):
                    best = str(node[key])
                    break
    return best


def fallback_question(plan: dict[str, Any], path: str) -> str:
    try:
        tokens = parse_path(path)
    except ValueError:
        return f"'{path}' 항목을 알려 주세요."
    leaf = next((t for t in reversed(tokens) if isinstance(t, str)), path)
    label = LABELS.get(leaf, leaf)
    ctx = _context(plan, tokens)
    return f"{'‘' + ctx + '’의 ' if ctx else ''}{label}을(를) 알려 주세요."


def write_questions(plan: dict[str, Any], paths: list[str], *, client: Any = None, model: str | None = None) -> list[dict[str, Any]]:
    """paths(비어 있는 항목)를 질문 목록 [{paths, question}]으로 바꾼다. 모든 경로가 정확히 한 질문에 들어간다."""
    if not paths:
        return []
    user = (f"<planning_doc>\n{json.dumps(plan, ensure_ascii=False, indent=2)}\n</planning_doc>\n\n"
            "<empty_paths>\n" + "\n".join(paths) + "\n</empty_paths>")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        data = run_structured(QUESTION_SYSTEM_PROMPT, user, QuestionSet, "question_set", client=client, model=model)
        for q in data["questions"]:
            ps = [p for p in q["paths"] if p in paths and p not in seen]
            text = q["question"].strip()
            if ps and text and not any(re.search(re.escape(p), text) for p in ps):   # 경로가 그대로 노출된 질문은 버린다
                out.append({"paths": ps, "question": text})
                seen.update(ps)
    except ExtractionError:
        pass
    for p in paths:                                        # 빠진 항목은 기본 질문으로
        if p not in seen:
            out.append({"paths": [p], "question": fallback_question(plan, p)})
    return out
