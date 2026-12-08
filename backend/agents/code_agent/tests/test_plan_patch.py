"""패치 방식 기획서 수정 + 부분 재생성 테스트. 실행: python tests/test_plan_patch.py"""
import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from partial import FULL, affected_features, regenerate_spec, replan_work, split_spec  # noqa: E402
from plan_patch import apply_patch, parse_path, patch_planning_doc  # noqa: E402
from schema import PlanningDoc  # noqa: E402
from spec_generator import validate_spec  # noqa: E402
from spec_schema import AXIS_IDS  # noqa: E402
from test_pipeline import plan_json, spec_json, work_plan_json  # noqa: E402
from test_tools import StepClient  # noqa: E402


def S(path, value):
    return {"op": "set", "path": path, "value_json": json.dumps(value, ensure_ascii=False)}


def test_parse_path():
    assert parse_path("release_scope.features[0].name") == ["release_scope", "features", 0, "name"]
    for bad in ["", "a..b[", "a[x]"]:
        try:
            parse_path(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_patch_changes_only_listed_paths_and_keeps_original():
    doc = plan_json()
    before = copy.deepcopy(doc)
    r = apply_patch(doc, [S("overview.project_name", "새 이름")])
    assert doc == before                                                    # 원본은 그대로
    assert r["applied"] == [("overview.project_name", "점검 안내", "새 이름")]
    new = r["doc"]
    new["overview"]["project_name"] = "점검 안내"
    assert new == before                                                    # 말하지 않은 항목은 글자 그대로


def test_append_delete_and_bad_paths():
    doc = plan_json()
    feat = {"id": None, "name": "새 기능", "behavior_and_value": None, "priority": None, "included_in_release": True, "completion_criteria": None}
    r = apply_patch(doc, [S("release_scope.features[3]", feat), S("overview.nope", "x"), S("overview.project_name", 5),
                          {"op": "delete", "path": "release_scope.features[0]", "value_json": None},
                          {"op": "delete", "path": "release_scope.features[1]", "value_json": None}])
    names = [f["name"] for f in r["doc"]["release_scope"]["features"]]
    assert names == ["알림 발송", "새 기능"]                                  # 번호가 큰 삭제부터 처리해 밀리지 않음
    assert {p for p, _ in r["rejected"]} == {"overview.nope", "overview.project_name"}
    PlanningDoc.model_validate(r["doc"])


def test_locked_items_need_confirmation():
    doc = plan_json()
    r = apply_patch(doc, [S("overview.project_name", "바꿈"), S("overview.summary", "요약")], locked={"overview.project_name"})
    assert r["doc"]["overview"]["project_name"] == "점검 안내" and r["doc"]["overview"]["summary"] == "요약"
    assert r["locked"] == [("overview.project_name", "점검 안내", "바꿈")]
    r2 = apply_patch(doc, r["locked_items"], force=True)
    assert r2["doc"]["overview"]["project_name"] == "바꿈"
    # 비어 있던 칸을 채우는 건 잠겨 있어도 막지 않는다
    r3 = apply_patch(doc, [S("overview.summary", "채움")], locked={"overview.summary"})
    assert r3["applied"] and not r3["locked"]


def test_patch_planning_doc_calls_model_with_doc_and_applies_patch():
    client = StepClient([{"changes": [S("overview.summary", "요약")]}])
    r = patch_planning_doc(plan_json(), "요약은 요약이야", empty_fields=["overview.summary"], client=client, model="m")
    msg = client.calls[0]["messages"][1]["content"]
    assert "<planning_doc>" in msg and "overview.summary" in msg and "요약은 요약이야" in msg
    assert r["applied"] == [("overview.summary", None, "요약")]


# ---------- 부분 재생성 ----------

def test_affected_features():
    old = plan_json()
    new = copy.deepcopy(old)
    new["release_scope"]["features"][0]["behavior_and_value"] = "바뀜"
    assert affected_features(old, new, ["release_scope.features[0].behavior_and_value"]) == {"FEAT-001"}
    assert affected_features(old, new, ["overview.project_name", "goals.expected_change"]) == set()      # 명세와 무관
    assert affected_features(old, new, ["release_scope.tech_stack[0].technology"]) == FULL                 # 공통 항목
    assert affected_features(old, new, ["policies.eligibility_and_permissions"]) == FULL
    new["policies"]["exceptions"] = [{"condition": "c", "system_response": None, "user_guidance": None, "recovery": None,
                                      "related_feature_ids": ["FEAT-002"]}]
    assert affected_features(old, new, ["policies.exceptions[0].condition"]) == {"FEAT-002"}               # 연결된 기능만
    new["policies"]["exceptions"][0]["related_feature_ids"] = []
    assert affected_features(old, new, ["policies.exceptions[0].condition"]) == FULL                      # 어느 기능인지 모르면 전체


def multi_spec():
    s = spec_json(["FEAT-001", "FEAT-002"], ["AC-001-01"])
    s["components"] = [{"name": "공지", "role": "표시", "feature_ids": ["FEAT-001"]},
                       {"name": "제한", "role": "안내", "feature_ids": ["FEAT-002"]}]
    s["open_questions"] = [{"feature_id": "FEAT-001", "axis": AXIS_IDS[0], "question": "옛 질문", "proposal": None}]
    return s


def ctx(plan):
    return dict(acceptance_criteria=None, screen_plan=None, tech_stack="화면: HTML", execution_contract=None)


def test_regenerate_spec_replaces_only_target_feature():
    plan, spec = plan_json(), multi_spec()
    part = spec_json(["FEAT-001"], ["AC-001-01"])
    part["components"] = [{"name": "공지(새)", "role": "표시", "feature_ids": ["FEAT-001"]}]
    client = StepClient([part])
    merged, problems = regenerate_spec(spec, plan, {"FEAT-001"}, ctx=ctx(plan), client=client, model="m")
    assert problems == []
    names = sorted(c["name"] for c in merged["components"])
    assert names == ["공지(새)", "제한"]                                   # FEAT-002 항목은 그대로
    assert merged["open_questions"] == []                                  # FEAT-001의 옛 질문은 새 결과로 교체
    assert [r for r in merged["checklist_results"] if r["feature_id"] == "FEAT-002"] == [r for r in spec["checklist_results"] if r["feature_id"] == "FEAT-002"]
    assert validate_spec(merged, ["FEAT-001", "FEAT-002"], ["AC-001-01"]) == []
    msg = client.calls[0]["messages"][1]["content"]
    assert "[부분 갱신]" in msg and "FEAT-002" not in msg.split("<features>")[1].split("</features>")[0]   # 모델에는 대상 기능만 요청
    assert len(client.calls) == 1 and "tools" not in client.calls[0] or not client.calls[0].get("tools")    # 도구 호출 없이 한 번


def test_regenerate_spec_falls_back_when_item_spans_features():
    spec = multi_spec()
    spec["components"][0]["feature_ids"] = ["FEAT-001", "FEAT-002"]        # 두 기능에 걸친 공용 항목
    assert split_spec(spec, {"FEAT-001"}) is None
    assert regenerate_spec(spec, plan_json(), {"FEAT-001"}, ctx=ctx(None), client=StepClient([]), model="m") is None


def test_replan_work_replaces_only_target_tasks_and_renumbers():
    plan, spec = plan_json(), multi_spec()
    wp = work_plan_json()                                                  # TASK-001(FEAT-001), TASK-002(FEAT-002)
    new = {"tasks": [{"id": "TASK-001", "title": "점검 시간(새)", "feature_ids": ["FEAT-001"], "ac_ids": ["AC-001-01"], "depends_on": [],
                      "files": [{"path": "index.html", "action": "modify", "purpose": "수정"},
                                {"path": "tests/test_page.py", "action": "modify", "purpose": "AC-001-01"}]}]}
    client = StepClient([new])
    merged, problems = replan_work(wp, spec, plan, {"FEAT-001"}, ctx=ctx(plan), client=client, model="m")
    assert problems == []
    assert [t["id"] for t in merged["tasks"]] == ["TASK-002", "TASK-003"]  # 남긴 작업은 그대로, 새 작업은 번호 이어서
    assert merged["tasks"][0] == wp["tasks"][1]
    assert merged["tasks"][1]["title"] == "점검 시간(새)"


def test_replan_work_falls_back_for_cross_feature_task():
    wp = work_plan_json()
    wp["tasks"][0]["feature_ids"] = ["FEAT-001", "FEAT-002"]
    assert replan_work(wp, multi_spec(), plan_json(), {"FEAT-001"}, ctx=ctx(None), client=StepClient([]), model="m") is None


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
