"""대화형 세션 테스트 (가짜 클라이언트). 실행: python tests/test_chat.py"""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from chat import run_chat  # noqa: E402
from chat_session import Session, planning_questions  # noqa: E402
from code_generator import revise_code  # noqa: E402
from extractor import ExtractionError  # noqa: E402
from spec_schema import AXIS_IDS  # noqa: E402
from test_code import call, final  # noqa: E402
from test_pipeline import plan_json, spec_json, work_plan_json  # noqa: E402
from test_tools import StepClient, tool_call  # noqa: E402


def spec_with_question():
    s = spec_json(["FEAT-001", "FEAT-002"], ["AC-001-01"])
    s["open_questions"] = [{"feature_id": "FEAT-001", "axis": AXIS_IDS[0], "question": "점검 시간대는?", "proposal": "새벽 2~4시"}]
    return s


def patch(*items):
    return {"changes": [{"op": "set", "path": p, "value_json": json.dumps(v, ensure_ascii=False)} for p, v in items]}


def new_session(client):
    tmp = Path(tempfile.mkdtemp())
    doc = tmp / "doc.md"
    doc.write_text("기획서 내용", encoding="utf-8")
    s = Session(str(tmp / "chat"), client=client, model="m")
    return s, doc, tmp


def test_planning_questions_skip_empty_lists_and_cap():
    qs = planning_questions(plan_json(), limit=3)
    assert len(qs) == 3 and all(not q["path"].endswith("[]") for q in qs)


def test_answer_applies_only_patched_items_and_locks_them():
    client = StepClient([plan_json(), patch(("overview.project_name", "새 이름")), patch(("overview.project_name", "또 바꿈"))])
    s, doc, _ = new_session(client)
    assert s.start(str(doc))
    res = s.answer_planning("프로젝트 이름은 새 이름")
    assert res["applied"] == [("overview.project_name", "점검 안내", "새 이름")]
    assert "프로젝트 이름은 새 이름" in client.calls[1]["messages"][1]["content"]       # 사용자의 말이 모델에 전달됨
    assert Session(str(s.dir)).state["plan"]["overview"]["project_name"] == "새 이름"   # 저장됨 (이어하기)
    again = s.answer_planning("아니 또 바꿔")                                            # 이미 정한 항목 → 확인 대기
    assert again["applied"] == [] and again["locked"] == [("overview.project_name", "새 이름", "또 바꿈")]
    assert s.state["plan"]["overview"]["project_name"] == "새 이름"
    assert s.confirm_overwrites()["applied"] and s.state["plan"]["overview"]["project_name"] == "또 바꿈"


def test_open_question_answer_becomes_decision_in_later_stages():
    client = StepClient([plan_json(), [tool_call([])], spec_with_question(), work_plan_json()])
    s, doc, _ = new_session(client)
    s.start(str(doc))
    s.make_spec()
    q = s.open_questions()
    assert len(q) == 1 and q[0]["proposal"] == "새벽 2~4시"
    d = s.answer_open_question(q[0]["index"], "")                  # Enter = 제안 수락
    assert "새벽 2~4시" in d and s.open_questions() == []
    s.make_work_plan(feedback="README는 한국어로")
    plan_prompt = client.calls[-1]["messages"][1]["content"]
    assert "대화로 정한 결정 사항" in plan_prompt and "새벽 2~4시" in plan_prompt and "README는 한국어로" in plan_prompt


def test_proposal_required_to_accept_blank():
    s, doc, _ = new_session(StepClient([plan_json(), [tool_call([])], spec_json(["FEAT-001", "FEAT-002"], ["AC-001-01"])]))
    s.start(str(doc))
    sp, _ = s.make_spec()
    sp["open_questions"] = [{"feature_id": "FEAT-001", "axis": AXIS_IDS[0], "question": "?", "proposal": None}]
    s.state["spec"] = sp
    try:
        s.answer_open_question(0, "")
    except ExtractionError:
        return
    raise AssertionError("제안이 없으면 빈 답을 받으면 안 됨")


def test_full_conversation_then_code_revision():
    part = spec_json(["FEAT-001"], ["AC-001-01"])                      # 질문에 답한 FEAT-001만 다시 만든 명세
    client = StepClient([
        plan_json(),                                                  # 시작: 처음부터 끝까지 추출
        {"questions": [{"paths": ["overview.team_name"], "question": "팀 이름이 어떻게 되나요?"}]},   # 사람이 읽는 질문
        patch(("overview.project_name", "새 이름")),                   # 기획서 답변: 바뀐 항목만
        [tool_call([])], spec_with_question(),                        # 명세 (처음에는 전체)
        part,                                                         # 질문 답을 반영해 FEAT-001만 다시
        work_plan_json(),                                             # 작업 계획
        [call("write_file", {"path": "index.html", "content": "<h1>점검</h1>"}, "w1"),
         call("write_file", {"path": "restrictions.html", "content": "<p>제한</p>"}, "w2"),
         call("write_file", {"path": "tests/test_page.py", "content": "# AC-001-01\n"}, "w3"),
         call("write_file", {"path": "README.md", "content": "```\npython -m http.server\n```\nhttp://localhost:8000\n"}, "w4")],
        final(),                                                      # 코드 요약
        [call("read_file", {"path": "index.html"}, "r1")],            # 수정: 읽기
        [call("write_file", {"path": "index.html", "content": "<h1>점검 안내</h1>"}, "w5"),
         call("write_file", {"path": "new_file.py", "content": "x"}, "w6")],   # 범위 밖(새 파일)은 거부돼야 함
        {"summary": "제목을 바꿨다", "task_status": [], "unresolved": ["new_file.py가 필요함"]},
    ])
    s, doc, _ = new_session(client)
    s.start(str(doc))
    inputs = iter(["프로젝트 이름은 새 이름", "/다음", "", "y", "제목을 '점검 안내'로 바꿔줘", "/종료"])
    lines = []
    run_chat(s, ask=lambda prompt: next(inputs), out=lines.append)
    text = "\n".join(lines)
    assert "1. 팀 이름이 어떻게 되나요?" in text and "overview.team_name" not in text.split("1. 팀 이름")[0].split("[기획서]")[-1]
    assert "overview.project_name" in text and "결정:" in text and "작업 계획" in text and "부분 갱신 완료" in text
    assert "바뀐 파일: index.html" in text and "범위 밖 쓰기 시도: new_file.py" in text
    assert (Path(s.workspace) / "index.html").read_text(encoding="utf-8") == "<h1>점검 안내</h1>"
    assert not (Path(s.workspace) / "new_file.py").exists()
    assert s.stage == "revise" and any(h["text"].startswith("수정 요청") for h in s.state["history"])
    assert "제목을 '점검 안내'로 바꿔줘" in client.calls[-2]["messages"][1]["content"]         # 수정 요청이 모델에 전달됨
    assert "index.html" in client.calls[-2]["messages"][1]["content"]                         # 현재 파일 목록도
    spec_call = client.calls[5]["messages"][1]["content"]                                      # 부분 갱신 호출
    assert "[부분 갱신]" in spec_call and "새벽 2~4시" in spec_call


def test_plan_edit_after_code_marks_only_affected_feature_and_syncs_code():
    edited = patch(("release_scope.features[0].behavior_and_value", "점검 시각을 크게 보여 준다"))
    part = spec_json(["FEAT-001"], ["AC-001-01"])
    new_task = {"tasks": [{"id": "TASK-001", "title": "시간 표시(새)", "feature_ids": ["FEAT-001"], "ac_ids": ["AC-001-01"], "depends_on": [],
                           "files": [{"path": "index.html", "action": "modify", "purpose": "수정"},
                                     {"path": "tests/test_page.py", "action": "modify", "purpose": "AC-001-01"}]}]}
    client = StepClient([
        plan_json(), [tool_call([])], spec_json(["FEAT-001", "FEAT-002"], ["AC-001-01"]), work_plan_json(),
        [call("write_file", {"path": "index.html", "content": "a"}, "w1"), call("write_file", {"path": "restrictions.html", "content": "b"}, "w2"),
         call("write_file", {"path": "tests/test_page.py", "content": "# AC-001-01\n"}, "w3"),
         call("write_file", {"path": "README.md", "content": "```\nx\n```\nhttp://localhost:8000\n"}, "w4")],
        final(),
        edited,                                                       # /기획수정
        part,                                                         # /명세갱신 (FEAT-001만)
        new_task,                                                     # /계획갱신 (FEAT-001 작업만)
        [call("write_file", {"path": "index.html", "content": "big"}, "w5")],       # /코드반영
        {"summary": "반영", "task_status": [], "unresolved": []},
    ])
    s, doc, _ = new_session(client)
    s.start(str(doc))
    s.make_spec()
    s.make_work_plan()
    s.write()
    s.answer_planning("점검 안내 동작을 바꿔")
    assert s.stale_summary() == {"spec": ["FEAT-001"], "work_plan": ["FEAT-001"], "code": ["FEAT-001"]}
    spec, problems, how = s.refresh_spec()
    assert how == "부분" and problems == []
    wp, problems, how = s.refresh_work_plan()
    assert how == "부분" and [t["id"] for t in wp["tasks"]] == ["TASK-002", "TASK-003"]
    result, report = s.sync_code()
    req = client.calls[-2]["messages"][1]["content"]
    assert "FEAT-001" in req and "release_scope.features[0].behavior_and_value" in req and "점검 시각을 크게" in req
    assert report["changed_files"] == ["index.html"]
    assert s.stale_summary() == {} and s.state["code_changes"] == []


def test_planning_prompts_are_natural_cached_and_fall_back():
    fail = {"questions": [{"paths": ["overview.team_name"], "question": "overview.team_name 알려줘"}]}   # 경로가 노출된 질문은 버림
    client = StepClient([plan_json(), fail])
    s, doc, _ = new_session(client)
    s.start(str(doc))
    items = s.planning_prompts()
    covered = [p for it in items for p in it["paths"]]
    assert covered == [q["path"] for q in s.questions()]                    # 모든 빈칸이 한 번씩
    assert all(not any(p in it["question"] for p in it["paths"]) for it in items)
    team = next(it for it in items if it["paths"] == ["overview.team_name"])
    assert team["question"] == "팀 이름을(를) 알려 주세요."                   # 기본 질문으로 대체
    assert s.planning_prompts() == items and len(client.calls) == 2         # 같은 빈칸이면 다시 호출하지 않음


def test_resume_continues_from_saved_stage():
    client = StepClient([plan_json(), [tool_call([])], spec_with_question()])
    s, doc, _ = new_session(client)
    s.start(str(doc))
    s.make_spec()
    again = Session(str(s.dir))
    assert again.stage == "spec" and len(again.open_questions()) == 1
    assert (s.dir / "tech_spec.json").is_file() and (s.dir / "planning.json").is_file()


def test_revise_without_code_is_error():
    tmp = tempfile.mkdtemp()
    try:
        revise_code("고쳐줘", {}, plan_json(), tmp, client=StepClient([]), model="m")
    except ExtractionError:
        return
    raise AssertionError("코드가 없으면 오류")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
