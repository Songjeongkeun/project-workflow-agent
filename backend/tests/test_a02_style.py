"""화면 설계 단계에서 올린 CSS가 Figma 작업(run_codex)까지 전달되는지 확인한다. Codex는 부르지 않는다."""
from types import SimpleNamespace

import pytest

from agents import a02_designer as a02


class Stop(Exception):
    pass


@pytest.fixture
def calls(tmp_path, monkeypatch):
    seen = []

    def fake_run_codex(input_file, existing_url=None, revision_request=None, css_file=None):
        seen.append({"request": revision_request, "css_file": css_file})
        raise Stop

    monkeypatch.setattr(a02, "STATE_DIR", tmp_path)
    monkeypatch.setattr(a02.figma_runner, "run_codex", fake_run_codex)
    (tmp_path / "p7_UI.json").write_text("{}", encoding="utf-8")
    return seen


def test_no_css_draws_without_style(calls):
    with pytest.raises(Stop):
        a02.design({"project_id": 7})
    assert calls == [{"request": None, "css_file": None}]


def test_uploaded_css_goes_to_figma(calls, tmp_path):
    css = tmp_path / "p7_style.css"
    css.write_text(":root{--brand:#333}", encoding="utf-8")
    with pytest.raises(Stop):
        a02.design({"project_id": 7})
    assert calls == [{"request": None, "css_file": str(css)}]


def test_revision_keeps_the_css(calls, tmp_path, monkeypatch):
    css = tmp_path / "p7_style.css"
    css.write_text(":root{--brand:#333}", encoding="utf-8")
    plan = SimpleNamespace(model_dump=lambda mode: {})
    monkeypatch.setattr(a02.ScreenPlan, "model_validate_json", classmethod(lambda cls, text: plan))
    monkeypatch.setattr(a02.llm_client, "revise_screen_plan", lambda old, request: plan)

    problem = a02._revise(tmp_path / "p7_UI.json", "버튼을 크게", str(css))

    assert problem == "Stop"
    assert calls == [{"request": "버튼을 크게", "css_file": str(css)}]
