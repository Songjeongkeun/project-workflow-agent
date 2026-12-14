"""A02가 Figma 작업 뒤 화면별 디자인 텍스트를 남기는지 확인한다. Codex는 부르지 않는다."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agents import a02_designer as a02


@pytest.fixture
def figma_done(tmp_path, monkeypatch):
    """Figma 작업은 끝났다고 치고, 화면 하나짜리 계획을 돌려준다."""
    monkeypatch.setattr(a02, "STATE_DIR", tmp_path)
    monkeypatch.setattr(a02.design_exporter, "OUTPUT_DIR", a02.design_exporter.OUTPUT_DIR)
    monkeypatch.setattr(a02.figma_runner, "run_codex", lambda *a, **kw: None)
    screen = SimpleNamespace(screen_id="SCR-001", name="홈", design_ref={"figma_url": "https://www.figma.com/design/k/f"})
    plan = SimpleNamespace(screens=[screen], model_dump=lambda mode: {})
    monkeypatch.setattr(a02.ScreenPlan, "model_validate_json", classmethod(lambda cls, text: plan))
    (tmp_path / "p7_UI.json").write_text("{}", encoding="utf-8")
    return tmp_path


def test_design_text_replaces_old_files(figma_done, monkeypatch):
    folder = figma_done / "design_context" / "p7_UI"
    folder.mkdir(parents=True)
    (folder / "SCR-OLD.txt").write_text("지난 화면", encoding="utf-8")
    old_result = {"failures": [{"screen_id": "SCR-OLD", "error": "지난번 실패"}]}
    (folder / "design_result.json").write_text(json.dumps(old_result), encoding="utf-8")

    def fake_export(input_file):
        out = a02.design_exporter.OUTPUT_DIR / Path(input_file).stem
        out.mkdir(parents=True, exist_ok=True)
        (out / "SCR-001.txt").write_text("홈 화면 디자인", encoding="utf-8")
        return 0

    monkeypatch.setattr(a02.design_exporter, "export_design_context", fake_export)
    out = a02.design({"project_id": 7})

    assert sorted(f.name for f in folder.iterdir()) == ["SCR-001.txt"]
    assert out["summary"] == "화면 1개 Figma 반영 (디자인 텍스트 1/1개)"  # 지난번 실패는 보이지 않는다


def test_screen_failure_reason_shows_in_summary(figma_done, monkeypatch):
    def partly_failed(input_file):
        out = a02.design_exporter.OUTPUT_DIR / Path(input_file).stem
        out.mkdir(parents=True, exist_ok=True)
        error = "Codex App Server 제한 시간 900초 초과\n자세한 로그 " + "x" * 200
        result = {"failures": [{"screen_id": "SCR-001", "error": error}]}
        (out / "design_result.json").write_text(json.dumps(result), encoding="utf-8")
        return 1

    monkeypatch.setattr(a02.design_exporter, "export_design_context", partly_failed)
    out = a02.design({"project_id": 7})

    assert out["summary"] == "화면 1개 Figma 반영 (디자인 텍스트 0/1개, 실패: SCR-001 Codex App Server 제한 시간 900초 초과)"


def test_export_failure_does_not_stop_a02(figma_done, monkeypatch):
    def broken(input_file):
        raise RuntimeError("Codex 없음")

    monkeypatch.setattr(a02.design_exporter, "export_design_context", broken)
    out = a02.design({"project_id": 7})

    assert out["check"]["passed"] is True
    assert out["summary"] == "화면 1개 Figma 반영 (디자인 텍스트 0/1개, 실패: Codex 없음)"


def test_text_note_lists_three_reasons_at_most():
    problems = [f"SCR-00{i} 시간 초과" for i in range(1, 6)]
    note = a02._text_note(0, 5, problems)
    assert note == " (디자인 텍스트 0/5개, 실패: SCR-001 시간 초과; SCR-002 시간 초과; SCR-003 시간 초과 외 2개)"
    assert a02._short("가" * 100).endswith("…") and len(a02._short("가" * 100)) == 81
