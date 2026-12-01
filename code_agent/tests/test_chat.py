"""대화형 세션 테스트 (가짜 클라이언트). 실행: python tests/test_chat.py"""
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


def new_session(client):
    tmp = Path(tempfile.mkdtemp())
    doc = tmp / "doc.md"
    doc.write_text("기획서 내용", encoding="utf-8")
    s = Session(str(tmp / "chat"), client=client, model="m")
    return s, doc, tmp


def test_planning_questions_skip_empty_lists_and_cap():
    qs = planning_questions(plan_json(), limit=3)
    assert len(qs) == 3 and all(not q["path"].endswith("[]") for q in qs)


def test_answer_updates_plan_and_reports_changes():
    changed = plan_json()
    changed["overview"]["project_name"] = "새 이름"
    client = StepClient([plan_json(), changed])
    s, doc, _ = new_session(client)
    assert s.start(str(doc))
    changes = s.answer_planning("프로젝트 이름은 새 이름")
    assert ("overview.project_name", "점검 안내", "새 이름") in changes
    assert "프로젝트 이름은 새 이름" in client.calls[1]["messages"][1]["content"]      # 사용자의 말이 모델에 전달됨
    assert "<previous" in client.calls[1]["messages"][1]["content"] or "점검 안내" in client.calls[1]["messages"][1]["content"]
    assert Session(str(s.dir)).state["plan"]["overview"]["project_name"] == "새 이름"   # 저장됨 (이어하기)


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
    changed = plan_json()
    changed["overview"]["project_name"] = "새 이름"
    client = StepClient([
        plan_json(),                                                  # 시작: 추출
        changed,                                                      # 기획서 답변 반영
        [tool_call([])], spec_with_question(),                        # 명세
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
    assert "overview.project_name" in text and "결정:" in text and "작업 계획" in text
    assert "바뀐 파일: index.html" in text and "범위 밖 쓰기 시도: new_file.py" in text
    assert (Path(s.workspace) / "index.html").read_text(encoding="utf-8") == "<h1>점검 안내</h1>"
    assert not (Path(s.workspace) / "new_file.py").exists()
    assert s.stage == "revise" and any(h["text"].startswith("수정 요청") for h in s.state["history"])
    assert "제목을 '점검 안내'로 바꿔줘" in client.calls[-2]["messages"][1]["content"]         # 수정 요청이 모델에 전달됨
    assert "index.html" in client.calls[-2]["messages"][1]["content"]                         # 현재 파일 목록도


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
