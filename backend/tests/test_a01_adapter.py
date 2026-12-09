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

    monkeypatch.setattr(a01_planner.agent.Project, "turn", turn)
    spec = (Path(a01_planner.AGENT_DIR) / "templates" / "planning_initial_input.txt").read_text(encoding="utf-8-sig")
    out = a01_planner.plan({"project_id": 2, "messages": [{"id": 1, "sender": "user", "kind": "description", "body": spec}]})
    assert out["reply"] == "등록했어요"
