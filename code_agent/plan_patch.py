"""챗봇으로 기획서를 고칠 때 쓰는 '패치' 방식.

처음 추출은 문서 전체를 읽어 전체 기획서를 만든다 (extractor.extract_planning_doc).
그 뒤 대화로 고칠 때는 모델이 '바뀌는 항목만' 돌려주고, 코드가 그것만 기획서에 적용한다.
  - 모델이 말하지 않은 항목은 코드가 그대로 두므로 글자 하나도 바뀌지 않는다.
  - 사용자가 이미 확정한 항목(locked)을 덮어쓰는 변경은 적용하지 않고 돌려보내 사용자에게 다시 확인한다.
  - 존재하지 않는 경로나 스키마에 맞지 않는 값은 거부하고 이유를 알려 준다.

경로 표기: overview.project_name, release_scope.features[0].name (목록 끝에 항목을 더할 때는 index를 길이와 같게)
"""
from __future__ import annotations

import copy
import json
import re
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from extractor import ExtractionError, run_structured
from schema import PlanningDoc, diff_docs  # noqa: F401  (diff_docs는 호출하는 쪽에서 같이 쓴다)

_TOKEN = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


class PatchItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["set", "delete"]
    path: str
    value_json: str | None  # set일 때 값을 JSON 문자열로 (예: "\"점검 안내\"", "true", "[\"a\"]", "null")


class PlanPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    changes: list[PatchItem]


PATCH_SYSTEM_PROMPT = """\
당신은 이미 만들어진 기획서(JSON)에 사용자의 말을 반영하기 위해 '바뀌는 항목만' 알려 주는 편집기입니다.
결과는 지정된 JSON 스키마의 JSON 객체 하나로만 응답하세요.

입력: <planning_doc>(현재 기획서), <empty_fields>(지금 비어 있는 항목 경로 일부), <user_input>(사용자의 말)

규칙
1. 사용자가 말했거나 말에서 직접 확인되는 내용만 반영합니다. 말하지 않은 값은 추측하거나 지어내지 않습니다.
2. 바꿀 항목만 changes에 넣습니다. 바꾸지 않는 항목은 절대 넣지 않습니다. 확인하는 말뿐이면 changes는 빈 배열입니다.
3. path는 기획서의 실제 경로입니다. 예: overview.project_name, release_scope.features[0].behavior_and_value
   목록의 기존 항목은 [번호]로 가리키고, 목록 끝에 새 항목을 더할 때는 번호를 현재 길이와 같게 하고 value_json에 항목 전체 객체를 넣습니다.
   문자열 목록(예: overview.team_members)에 항목을 더할 때도 같은 방식입니다.
4. op=set은 value_json에 새 값을 JSON 문자열로 넣습니다. 값을 비우려면 "null"(목록은 "[]")을 씁니다.
   op=delete는 목록의 항목을 지울 때만 쓰고 value_json은 null입니다.
5. 값의 형식은 기존 기획서와 같아야 합니다(문자열은 문자열, 목록은 목록, 참/거짓은 true/false).
6. 수치와 고유명사는 사용자가 말한 표현 그대로 씁니다. "미정", "아직 모름"은 값으로 쓰지 않고 null로 둡니다.
7. 같은 값이 다른 섹션에도 있어 서로 맞아야 하면(예: 목표 수치와 사후 점검) 함께 바꿉니다.
8. 문서에 없는 기능 ID, 화면 ID를 새로 만들지 않습니다(id는 null).
"""


def parse_path(path: str) -> list[str | int]:
    tokens: list[str | int] = []
    pos = 0
    for m in _TOKEN.finditer(path):
        if path[pos:m.start()].strip(".") != "":
            raise ValueError(f"경로 형식이 올바르지 않습니다: {path}")
        pos = m.end()
        tokens.append(m.group(1) if m.group(1) is not None else int(m.group(2)))
    if not tokens or path[pos:].strip(".") != "":
        raise ValueError(f"경로 형식이 올바르지 않습니다: {path}")
    return tokens


def _walk(doc: Any, tokens: list[str | int]) -> Any:
    cur = doc
    for t in tokens:
        if isinstance(t, int):
            if not isinstance(cur, list) or t >= len(cur):
                raise ValueError("목록에 그 번호의 항목이 없습니다.")
            cur = cur[t]
        else:
            if not isinstance(cur, dict) or t not in cur:
                raise ValueError(f"'{t}' 항목이 기획서에 없습니다.")
            cur = cur[t]
    return cur


def _is_empty(v: Any) -> bool:
    return v is None or v == [] or v == ""


def _conflicts(path: str, locked: set[str]) -> bool:
    for l in locked:
        if path == l or path.startswith((l + ".", l + "[")) or l.startswith((path + ".", path + "[")):
            return True
    return False


def _apply_one(doc: dict[str, Any], item: dict[str, Any]) -> tuple[Any, Any]:
    """항목 하나를 doc에 적용한다 (doc을 직접 바꿈). 반환: (이전 값, 새 값). 실패하면 ValueError."""
    tokens = parse_path(item["path"])
    parent = _walk(doc, tokens[:-1])
    last = tokens[-1]
    if item["op"] == "delete":
        if not isinstance(last, int) or not isinstance(parent, list) or last >= len(parent):
            raise ValueError("delete는 목록의 기존 항목에만 쓸 수 있습니다.")
        return parent.pop(last), None
    try:
        value = json.loads(item["value_json"]) if item["value_json"] is not None else None
    except json.JSONDecodeError:
        raise ValueError("value_json이 올바른 JSON이 아닙니다.") from None
    if isinstance(last, int):
        if not isinstance(parent, list) or last > len(parent):
            raise ValueError("목록 번호가 범위를 벗어났습니다.")
        if last == len(parent):
            parent.append(value)
            return None, value
        old, parent[last] = parent[last], value
        return old, value
    if not isinstance(parent, dict) or last not in parent:
        raise ValueError(f"'{last}' 항목이 기획서에 없습니다.")
    old, parent[last] = parent[last], value
    return old, value


def apply_patch(
    doc: dict[str, Any], changes: list[dict[str, Any]], *, locked: set[str] | None = None, force: bool = False,
) -> dict[str, Any]:
    """패치를 적용한 새 기획서를 돌려준다 (doc은 바뀌지 않음).

    반환: {"doc": 새 기획서, "applied": [(경로, 이전, 새)], "locked": [(경로, 이전, 새)](확정 항목이라 보류, 원래 변경은 locked_items),
           "rejected": [(경로, 이유)]}
    삭제(delete)는 같은 목록에서 번호가 큰 것부터 처리해 번호가 밀리지 않게 한다.
    """
    locked = locked or set()
    result: dict[str, Any] = {"doc": copy.deepcopy(doc), "applied": [], "locked": [], "locked_items": [], "rejected": []}
    sets = [c for c in changes if c["op"] == "set"]
    dels = sorted((c for c in changes if c["op"] == "delete"), key=lambda c: c["path"], reverse=True)
    for item in sets + dels:
        trial = copy.deepcopy(result["doc"])
        try:
            old, new = _apply_one(trial, item)
            PlanningDoc.model_validate(trial)
        except (ValueError, ValidationError) as e:
            reason = "기획서 형식에 맞지 않는 값입니다." if isinstance(e, ValidationError) else str(e)
            result["rejected"].append((item["path"], reason))
            continue
        if not force and not _is_empty(old) and _conflicts(item["path"], locked):
            result["locked"].append((item["path"], old, new))
            result["locked_items"].append(item)
            continue
        result["doc"] = trial
        result["applied"].append((item["path"], old, new))
    return result


def patch_planning_doc(
    previous: dict[str, Any],
    instruction: str,
    *,
    empty_fields: list[str] | None = None,
    locked: set[str] | None = None,
    force: bool = False,
    client: Any = None,
    model: str | None = None,
    today: str | None = None,
) -> dict[str, Any]:
    """대화로 받은 말을 기획서에 반영한다. 모델은 바뀌는 항목만 돌려주고 코드가 적용한다. apply_patch의 결과 형식."""
    if not previous:
        raise ExtractionError("수정할 기존 기획서가 없습니다.")
    if not instruction.strip():
        raise ExtractionError("입력이 비어 있습니다.")
    parts = [f"오늘 날짜: {today or date.today().isoformat()}",
             f"<planning_doc>\n{json.dumps(previous, ensure_ascii=False, indent=2)}\n</planning_doc>"]
    if empty_fields:
        parts.append("<empty_fields>\n" + "\n".join(empty_fields) + "\n</empty_fields>")
    parts.append(f"<user_input>\n{instruction}\n</user_input>")
    patch = run_structured(PATCH_SYSTEM_PROMPT, "\n\n".join(parts), PlanPatch, "plan_patch", client=client, model=model)
    return apply_patch(previous, patch["changes"], locked=locked, force=force)
