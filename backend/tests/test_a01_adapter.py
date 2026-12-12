"""A01 어댑터: 첫 명세서를 기획 에이전트가 받는 TXT 파일 모양으로 넘기는지 (모델은 부르지 않는다).

    pytest -q tests/test_a01_adapter.py
"""

import pytest

from agents import a01_planner


def test_first_spec_is_sent_as_txt_and_bad_form_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(a01_planner, "STATE_ROOT", tmp_path)
    seen = []
    real_turn = a01_planner.agent.Project.turn

    def turn(self, text, *args, **kwargs):
        seen.append(type(text).__name__)
        return real_turn(self, text, *args, **kwargs)

    monkeypatch.setattr(a01_planner.agent.Project, "turn", turn)
    # 양식에 맞지 않는 명세서: 등록 검사에서 막히므로 모델을 부르지 않는다
    bad = "요구사항 명세서\n\n[개요]\n프로젝트명: 도서 대여\n"
    with pytest.raises(Exception) as e:
        a01_planner.plan({"project_id": 1, "messages": [{"id": 1, "sender": "user", "kind": "description", "body": bad}]})
    assert seen == ["DocumentInput"]  # 글이 아니라 파일 모양으로 넘겼다
    assert "등록" in str(e.value) or "양식" in str(e.value) or "항목" in str(e.value)


def test_first_spec_that_passes_the_form_goes_through(tmp_path, monkeypatch):
    """양식에 맞는 명세서는 등록되고 오류 없이 기획서를 돌려준다 (분석 단계의 모델 호출은 빼고 등록만 한다)."""
    from pathlib import Path

    monkeypatch.setattr(a01_planner, "STATE_ROOT", tmp_path)

    def turn(self, text, *args, **kwargs):
        assert type(text).__name__ == "DocumentInput"
        self.register_initial_document(text)
        return "등록했어요"

    real_read = a01_planner.agent.Project.read

    def read(self):
        # 분석(모델 호출)은 건너뛰었으니, 등록된 뒤에는 분석까지 끝난 것으로 본다
        state = real_read(self)
        if state.initial_input_status == "accepted":
            state.initial_analysis_status = "completed"
        return state

    monkeypatch.setattr(a01_planner.agent.Project, "turn", turn)
    monkeypatch.setattr(a01_planner.agent.Project, "read", read)
    spec = (Path(a01_planner.AGENT_DIR) / "templates" / "planning_initial_input.txt").read_text(encoding="utf-8-sig")
    out = a01_planner.plan({"project_id": 2, "messages": [{"id": 1, "sender": "user", "kind": "description", "body": spec}]})
    assert out["reply"] == "등록했어요"


def test_spec_registered_but_not_analyzed_fails_without_draft(tmp_path, monkeypatch):
    """등록은 됐지만 첫 분석이 끝나지 않으면(모델 오류 등) 빈 기획서 대신 실패로 알리고, 다시 올리면 파일로 넘긴다."""
    from pathlib import Path

    monkeypatch.setattr(a01_planner, "STATE_ROOT", tmp_path)
    seen = []

    def turn(self, text, *args, **kwargs):
        seen.append(type(text).__name__)
        if self.read().initial_input_status == "not_received":
            self.register_initial_document(text)
        return "분석이 완료되지 않았어요"

    monkeypatch.setattr(a01_planner.agent.Project, "turn", turn)
    spec = (Path(a01_planner.AGENT_DIR) / "templates" / "planning_initial_input.txt").read_text(encoding="utf-8-sig")
    for mid in (1, 2):  # 처음 올림, 다시 올림
        with pytest.raises(Exception) as e:
            a01_planner.plan({"project_id": 3, "messages": [{"id": mid, "sender": "user", "kind": "description", "body": spec}]})
        assert "분석이 완료되지 않았어요" in str(e.value)
    assert seen == ["DocumentInput", "DocumentInput"]


def test_only_latest_spec_is_sent_when_reuploaded(tmp_path, monkeypatch):
    """실패한 명세서 뒤에 다시 올린 명세서가 있으면 마지막 것만 넘긴다."""
    monkeypatch.setattr(a01_planner, "STATE_ROOT", tmp_path)
    seen = []

    def turn(self, text, *args, **kwargs):
        seen.append(text.text)
        raise Exception("멈춤")

    monkeypatch.setattr(a01_planner.agent.Project, "turn", turn)
    msgs = [{"id": 1, "sender": "user", "kind": "description", "body": "첫 명세서"},
            {"id": 2, "sender": "user", "kind": "description", "body": "고친 명세서"}]
    with pytest.raises(Exception):
        a01_planner.plan({"project_id": 4, "messages": msgs})
    assert seen == ["고친 명세서"]


def test_change_request_messages_are_sent_once_as_change_request(tmp_path, monkeypatch):
    """변경 요청 메시지는 메시지로 넘기지 않고 변경 요청으로 한 번만 넘긴다.
    앞 변경 요청이 실패해 커서가 그 앞에 멈춰 있어도, 다음 변경 요청 때 앞 것을 다시 넘기지 않는다."""
    monkeypatch.setattr(a01_planner, "STATE_ROOT", tmp_path)
    (tmp_path / "projects").mkdir(parents=True)
    (tmp_path / "projects" / "p5.orbit.json").write_text('{"last": 1}', encoding="utf-8")  # 명세서(1)까지 반영함
    seen = []

    def turn(self, text, *args, **kwargs):
        seen.append(text)
        raise Exception("반영하지 못함")

    monkeypatch.setattr(a01_planner.agent.Project, "turn", turn)
    msgs = [{"id": 1, "sender": "user", "kind": "description", "body": "명세서"},
            {"id": 2, "sender": "user", "kind": "revision", "body": "로그인 추가 (길게)", "change_request": True}]
    with pytest.raises(Exception):
        a01_planner.plan({"project_id": 5, "messages": msgs, "change_request": "로그인 추가 (길게)"})
    assert seen == ["로그인 추가 (길게)"]  # 두 번이 아니라 한 번

    msgs += [{"id": 3, "sender": "user", "kind": "revision", "body": "G1 반려 의견", "change_request": False},
             {"id": 4, "sender": "user", "kind": "revision", "body": "로그인 화면", "change_request": True}]
    seen.clear()
    with pytest.raises(Exception):
        a01_planner.plan({"project_id": 5, "messages": msgs, "change_request": "로그인 화면"})
    assert seen == ["G1 반려 의견"]  # 변경 요청이 아닌 수정 요청 메시지는 그대로 넘긴다 (실패한 앞 변경 요청은 넘기지 않는다)


def test_keep_and_restore_confirmed_state(tmp_path, monkeypatch):
    """확정 때 보관한 상태로 되돌린다. 확정 때 없던 파일은 지우고, 커서는 건드리지 않는다."""
    monkeypatch.setattr(a01_planner, "STATE_ROOT", tmp_path)
    (tmp_path / "projects").mkdir()
    (tmp_path / "outputs").mkdir()
    state, req = tmp_path / "projects" / "p3.json", tmp_path / "outputs" / "p3_requirements.json"
    pdf, cursor = tmp_path / "outputs" / "p3_planning.pdf", tmp_path / "projects" / "p3.orbit.json"

    with pytest.raises(Exception, match="보관한 확정본"):
        a01_planner.restore_confirmed(3)
    state.write_text("확정", encoding="utf-8")
    req.write_text("확정 요구사항", encoding="utf-8")
    a01_planner.keep_confirmed(3)

    state.write_text("바뀐 초안", encoding="utf-8")
    req.write_text("바뀐 요구사항", encoding="utf-8")
    pdf.write_bytes(b"%PDF draft")
    cursor.write_text('{"last": 9}', encoding="utf-8")
    a01_planner.restore_confirmed(3)
    assert state.read_text(encoding="utf-8") == "확정" and req.read_text(encoding="utf-8") == "확정 요구사항"
    assert not pdf.exists() and cursor.read_text(encoding="utf-8") == '{"last": 9}'
