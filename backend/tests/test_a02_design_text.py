"""A02가 Figma 작업 뒤 화면별 디자인 텍스트를 남기는지 확인한다. Codex는 부르지 않는다."""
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

    def fake_export(input_file):
        out = a02.design_exporter.OUTPUT_DIR / Path(input_file).stem
        out.mkdir(parents=True, exist_ok=True)
        (out / "SCR-001.txt").write_text("홈 화면 디자인", encoding="utf-8")
        return 0

    monkeypatch.setattr(a02.design_exporter, "export_design_context", fake_export)
    out = a02.design({"project_id": 7})

    assert sorted(f.name for f in folder.iterdir()) == ["SCR-001.txt"]
    assert out["summary"] == "화면 1개 Figma 반영 (디자인 텍스트 1/1개)"


def test_export_failure_does_not_stop_a02(figma_done, monkeypatch):
    def broken(input_file):
        raise RuntimeError("Codex 없음")

    monkeypatch.setattr(a02.design_exporter, "export_design_context", broken)
    out = a02.design({"project_id": 7})

    assert out["check"]["passed"] is True
    assert out["summary"] == "화면 1개 Figma 반영 (디자인 텍스트 0/1개)"
