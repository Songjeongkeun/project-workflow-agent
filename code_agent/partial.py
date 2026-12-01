"""챗봇으로 고친 뒤, 바뀐 기능만 다시 만들어 기존 결과에 끼워 넣는다 (기술 명세, 작업 계획).

처음 만들 때는 전체를 만든다 (spec_generator.generate_tech_spec / code_generator.plan_work).
여기서는 '영향받은 기능'만 다시 만들고, 나머지 항목은 글자 그대로 둔다.
끼워 넣기가 안전하지 않으면(여러 기능에 걸친 항목이 있거나, 기획서의 공통 항목이 바뀐 경우) None/FULL을 돌려줘서
호출한 쪽이 전체 재생성으로 돌아가게 한다.
"""
from __future__ import annotations

import copy
import re
from typing import Any

from code_generator import plan_work, validate_work_plan
from spec_generator import assign_feature_ids, derive_acceptance_criteria, generate_tech_spec, validate_spec

FULL = "FULL"  # affected_features가 '전체를 다시 만들어야 함'을 뜻할 때

ITEM_GROUPS = ("components", "data_entities", "apis", "state_machines")
COSMETIC = ("overview", "release_plan", "user_problem", "goals")  # 기술 명세에 영향을 주지 않는 섹션
WITH_RELATED_IDS = ("user_experience.screens", "policies.exceptions", "data_rules.fields")


def _feature_ids_by_index(plan: dict[str, Any]) -> dict[int, str]:
    """기획서 features 목록의 번호 → 기능 ID (이번 출시에 포함된 기능만)."""
    raw = (plan.get("release_scope") or {}).get("features") or []
    tagged = {"release_scope": {"features": [{**f, "_i": i} for i, f in enumerate(raw)]}}
    return {f["_i"]: f["id"] for f in assign_feature_ids(tagged)}


def affected_features(old: dict[str, Any], new: dict[str, Any], changed_paths: list[str]) -> set[str] | str:
    """바뀐 경로들이 영향을 주는 기능 ID 집합. 기술 명세에 영향이 없으면 빈 집합, 전체를 다시 봐야 하면 FULL."""
    by_old, by_new = _feature_ids_by_index(old), _feature_ids_by_index(new)
    for i in set(by_old) & set(by_new):
        if by_old[i] != by_new[i]:
            return FULL  # 번호를 새로 매기면서 ID가 바뀜
    result: set[str] = set()
    for path in changed_paths:
        head = re.split(r"[.\[]", path, 1)[0]
        if head in COSMETIC:
            continue
        m = re.match(r"release_scope\.features\[(\d+)\]", path)
        if m:
            i = int(m.group(1))
            result |= {x for x in (by_old.get(i), by_new.get(i)) if x}
            continue
        if path.startswith("release_scope.features"):
            return FULL  # 기능 목록 전체를 바꾼 경우
        sec = next((s for s in WITH_RELATED_IDS if path.startswith(s + "[")), None)
        if sec:
            idx = re.match(re.escape(sec) + r"\[(\d+)\]", path)
            ids: set[str] = set()
            for doc in (old, new):
                node: Any = doc
                for k in sec.split("."):
                    node = (node or {}).get(k)
                try:
                    ids |= set((node or [])[int(idx.group(1))].get("related_feature_ids") or [])
                except (IndexError, AttributeError):
                    pass
            known = set(by_old.values()) | set(by_new.values())
            if not ids or not ids <= known:
                return FULL  # 어느 기능 것인지 모르면 전체
            result |= ids
            continue
        return FULL  # 기술 스택, 실행 방법, 공통 정책 등
    return result


def sub_plan(plan: dict[str, Any], targets: set[str]) -> dict[str, Any]:
    """targets 기능만 '이번 출시 포함'으로 남긴 기획서 복사본. ID는 원래 기획서 기준으로 고정해 둔다."""
    out = copy.deepcopy(plan)
    ids = _feature_ids_by_index(plan)
    for i, f in enumerate(out["release_scope"]["features"]):
        if i in ids:
            f["id"] = ids[i]
            if ids[i] not in targets:
                f["included_in_release"] = False
    return out


def _owned(item: dict[str, Any], scope: set[str]) -> bool | None:
    """항목이 scope 기능만의 것이면 True, scope와 무관하면 False, 걸쳐 있으면 None."""
    ids = set(item.get("feature_ids") or ([item["feature_id"]] if item.get("feature_id") else []))
    if not ids or not (ids & scope):
        return False
    return True if ids <= scope else None


def split_spec(spec: dict[str, Any], scope: set[str]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """spec을 (scope 기능만의 항목, 나머지)로 나눈다. 여러 기능에 걸친 항목이 있으면 None."""
    mine: dict[str, Any] = {}
    rest: dict[str, Any] = {}
    for group in (*ITEM_GROUPS, "checklist_results", "open_questions"):
        mine[group], rest[group] = [], []
        for it in spec.get(group, []):
            own = _owned(it, scope)
            if own is None:
                return None
            (mine if own else rest)[group].append(it)
    return mine, rest


def regenerate_spec(
    spec: dict[str, Any], plan: dict[str, Any], targets: set[str], *, ctx: dict[str, Any], client: Any = None,
    model: str | None = None, removed: set[str] | None = None,
) -> tuple[dict[str, Any], list[str]] | None:
    """targets 기능의 명세만 다시 만들어 기존 명세에 끼워 넣는다. 안전하지 않으면 None (전체 재생성 필요).

    removed: 기획서에서 빠진 기능 (항목만 지우고 다시 만들지 않음).
    """
    removed = removed or set()
    parts = split_spec(spec, targets | removed)
    if parts is None:
        return None
    old_mine, rest = parts
    sp = sub_plan(plan, targets)
    new_part: dict[str, Any] = {g: [] for g in (*ITEM_GROUPS, "checklist_results", "open_questions")}
    if targets:
        sub_ctx = dict(ctx)
        sub_ctx["acceptance_criteria"] = derive_acceptance_criteria(sp) or None
        note = "[부분 갱신] 위 <features>에 있는 기능에 대해서만 명세를 만듭니다. 이전 명세(previous_tech_spec)는 이 기능들의 기존 항목입니다."
        sub_ctx["execution_contract"] = "\n\n".join(x for x in (sub_ctx.get("execution_contract"), note) if x)
        new_part, problems = generate_tech_spec(
            sp, previous=old_mine if any(old_mine.values()) else None, use_domain_tools=False,
            client=client, model=model, **sub_ctx,
        )
        if problems:
            return {g: rest[g] + new_part.get(g, []) for g in rest}, problems
    merged = {g: rest[g] + new_part.get(g, []) for g in rest}
    ids = [f["id"] for f in assign_feature_ids(plan)]
    problems = validate_spec(merged, ids, [a["id"] for a in derive_acceptance_criteria(plan)])
    return merged, problems


def _task_num(task_id: str) -> int:
    m = re.search(r"(\d+)$", task_id)
    return int(m.group(1)) if m else 0


def replan_work(
    work_plan: dict[str, Any], spec: dict[str, Any], plan: dict[str, Any], targets: set[str], *, ctx: dict[str, Any],
    client: Any = None, model: str | None = None, removed: set[str] | None = None,
) -> tuple[dict[str, Any], list[str]] | None:
    """targets 기능의 작업만 다시 계획해 끼워 넣는다. 안전하지 않으면 None (전체 재계획 필요)."""
    removed = removed or set()
    scope = targets | removed
    dropped = [t for t in work_plan["tasks"] if set(t["feature_ids"]) <= scope and t["feature_ids"]]
    kept = [t for t in work_plan["tasks"] if t not in dropped]
    if any(set(t["feature_ids"]) & scope for t in kept):
        return None  # 여러 기능에 걸친 작업
    dropped_ids = {t["id"] for t in dropped}
    if any(set(t["depends_on"]) & dropped_ids for t in kept):
        return None  # 남기는 작업이 지울 작업에 기대고 있음
    new_tasks: list[dict[str, Any]] = []
    if targets:
        sp = sub_plan(plan, targets)
        sub_spec = split_spec(spec, targets)
        if sub_spec is None:
            return None
        sub_ctx = dict(ctx)
        sub_ctx["acceptance_criteria"] = derive_acceptance_criteria(sp) or None
        note = "[부분 갱신] 위 <features>에 있는 기능의 작업만 계획합니다. 이미 만든 다른 기능의 파일은 필요하면 modify로 수정할 수 있습니다."
        sub_ctx["execution_contract"] = "\n\n".join(x for x in (sub_ctx.get("execution_contract"), note) if x)
        wp, problems = plan_work(sub_spec[0], sp, client=client, model=model, **sub_ctx)
        if problems:
            return {"tasks": kept + wp["tasks"]}, problems
        start = max([_task_num(t["id"]) for t in kept] + [0])
        remap = {t["id"]: f"TASK-{start + i:03d}" for i, t in enumerate(wp["tasks"], 1)}
        new_tasks = [{**t, "id": remap[t["id"]], "depends_on": [remap.get(d, d) for d in t["depends_on"]]} for t in wp["tasks"]]
    merged = {"tasks": kept + new_tasks}
    problems = validate_work_plan(
        merged, [f["id"] for f in assign_feature_ids(plan)], [a["id"] for a in derive_acceptance_criteria(plan)],
    )
    return merged, problems
