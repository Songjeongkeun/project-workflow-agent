"""A03 다시 개발: 고칠 것이 있으면 처음부터 다시 쓰지 않고 revise_code로 고칠 곳만 고친다. 모델은 부르지 않는다."""

import pytest

from agents import a03_developer
from workspace_server import gitops

PLAN = {"tasks": [{"id": "T1", "files": [{"path": "app.py", "action": "create", "purpose": "서버"}]}]}
SPEC = {"apis": [{"path": "/health"}]}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """코드가 한 번 써져 커밋된 작업 공간. 실제 code_agent 함수는 부르면 실패하게 막는다."""
    root = tmp_path / "ws"
    root.mkdir()
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    gitops.ensure_repo(root)
    gitops.git(root, "add", "-A")
    gitops.git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "v1")
    monkeypatch.setattr(a03_developer, "workspace_dir", lambda pid: root)
    monkeypatch.setattr(a03_developer, "STATE_DIR", tmp_path / "state")

    def forbidden(*a, **kw):
        raise AssertionError("다시 개발할 때 처음부터 다시 쓰면 안 된다")

    for name in ("write_code", "plan_work", "generate_tech_spec"):
        monkeypatch.setattr(a03_developer, name, forbidden)
    # LibreOffice를 부르지 않게 PDF 만들기를 바꾼다. 받은 명세를 기억한다
    monkeypatch.setattr(a03_developer.api_spec_doc, "render_pdf", lambda spec: (PDF_SPECS.append(spec), b"%PDF-fake")[1])
    PDF_SPECS.clear()
    return root


PDF_SPECS: list[dict] = []


def ctx(feedback):
    return {
        "project_id": 1, "run_id": 7, "planning": {}, "criteria": [], "feedback": feedback,
        "candidate_sha": "0" * 40, "screen_plan": None,
        "tech_spec": {**SPEC, "work_plan": PLAN, "planned_paths": ["app.py"], "spec_problems": [], "base_sha": "b" * 40},
    }


def test_rework_revises_existing_code(workspace, monkeypatch):
    got = {}

    def fake_revise(request, spec, plan, root, **kw):
        got.update(request=request, spec=spec, contract=kw["execution_contract"])
        (workspace / "app.py").write_text("print('v2')\n", encoding="utf-8")
        return {"summary": "고쳤다", "unresolved": []}, {"changed_files": ["app.py"], "scope_violations": [], "entry_warnings": [], "tests": None}

    monkeypatch.setattr(a03_developer, "revise_code", fake_revise)
    out = a03_developer.develop(ctx(["G3 반려: 취소 버튼이 없다", "실패한 완료 조건: AC-03"]))

    assert got["request"] == "- G3 반려: 취소 버튼이 없다\n- 실패한 완료 조건: AC-03"
    assert "work_plan" not in got["spec"] and got["spec"]["apis"] == SPEC["apis"]
    assert "취소 버튼" not in got["contract"]  # 고칠 것은 실행 계약에 붙이지 않고 따로 준다
    assert out["candidate_sha"] == gitops.git(workspace, "rev-parse", "HEAD")
    assert out["summary"].startswith("파일 1개 수정") and "고칠 곳만 수정" in out["summary"]
    assert out["tech_spec"]["work_plan"] == PLAN and out["tech_spec"]["base_sha"] == "b" * 40
    assert (workspace / "docker-compose.yml").is_file()
    # 명세는 다시 만들지 않고, 이번 수정 기록을 명세에 쌓아 명세서(PDF·Notion)에 보인다
    [rev] = out["tech_spec"]["revisions"]
    assert rev["requests"] == ["G3 반려: 취소 버튼이 없다", "실패한 완료 조건: AC-03"]
    assert rev["changed_files"] == ["app.py"] and rev["summary"] == "고쳤다"
    assert "revisions" not in got["spec"]  # 수정 기록은 코드 수정 모델에 넘기지 않는다
    # API 명세서 PDF가 코드와 같은 커밋에 들어가고, Notion에 붙일 최신 PDF도 남는다
    assert PDF_SPECS == [{**SPEC, "revisions": [rev]}]
    assert gitops.git(workspace, "show", f"{out['candidate_sha']}:docs/API_명세서.pdf") == "%PDF-fake"
    assert a03_developer.api_pdf_path(1).read_bytes() == b"%PDF-fake"


def test_api_pdf_failure_does_not_stop_a03(workspace, monkeypatch):
    def fake_revise(request, spec, plan, root, **kw):
        (workspace / "app.py").write_text("print('v2')\n", encoding="utf-8")
        return {"summary": "고쳤다", "unresolved": []}, {"changed_files": ["app.py"], "scope_violations": [], "entry_warnings": [], "tests": None}

    def broken(spec):
        raise RuntimeError("LibreOffice를 설치하세요")

    monkeypatch.setattr(a03_developer, "revise_code", fake_revise)
    monkeypatch.setattr(a03_developer.api_spec_doc, "render_pdf", broken)
    out = a03_developer.develop(ctx(["G4 반려: 고쳐 주세요"]))
    assert "API 명세서 PDF를 만들지 못함: LibreOffice를 설치하세요" in out["summary"]
    assert out["candidate_sha"] == gitops.git(workspace, "rev-parse", "HEAD")
    assert not (workspace / "docs" / "API_명세서.pdf").exists()


def test_rework_without_changes_fails(workspace, monkeypatch):
    head = gitops.git(workspace, "rev-parse", "HEAD")
    monkeypatch.setattr(
        a03_developer, "revise_code",
        lambda *a, **kw: ({"summary": "못 고쳤다", "unresolved": ["새 파일 cancel.py가 필요합니다"]},
                          {"changed_files": [], "scope_violations": [], "entry_warnings": [], "tests": None}),
    )
    with pytest.raises(Exception, match="새 파일 cancel.py가 필요합니다"):
        a03_developer.develop(ctx(["G3 반려: 취소 기능이 없다"]))
    assert gitops.git(workspace, "rev-parse", "HEAD") == head  # 새 후보를 만들지 않는다


def test_unresolved_questions_reach_summary(workspace, monkeypatch):
    def fake_revise(request, spec, plan, root, **kw):
        (workspace / "app.py").write_text("print('v2')\n", encoding="utf-8")
        return ({"summary": "일부 고쳤다", "unresolved": ["취소 기한을 정해 주세요"]},
                {"changed_files": ["app.py"], "scope_violations": ["new.py"], "entry_warnings": [], "tests": None})

    monkeypatch.setattr(a03_developer, "revise_code", fake_revise)
    out = a03_developer.develop(ctx(["개발 담당 요청: 취소 기능"]))
    assert "남은 질문: 취소 기한을 정해 주세요" in out["summary"]
    assert out["out_of_plan"] == [{"path": "new.py", "reason": "지금 있는 파일만 고칠 수 있어 쓰지 않았습니다."}]


def test_revisions_pile_up_across_rework(workspace, monkeypatch):
    def fake_revise(request, spec, plan, root, **kw):
        (workspace / "app.py").write_text(f"print({len(PDF_SPECS)})\n", encoding="utf-8")
        return {"summary": "고쳤다", "unresolved": []}, {"changed_files": ["app.py"], "scope_violations": [], "entry_warnings": [], "tests": None}

    monkeypatch.setattr(a03_developer, "revise_code", fake_revise)
    first = a03_developer.develop(ctx(["G4 반려: 첫 번째"]))
    again = {**ctx(["QA 결함 EXP-01 빈 제목:\n  - 입력과 행동: 제목 비우기"]), "tech_spec": first["tech_spec"]}
    second = a03_developer.develop(again)
    assert [r["requests"] for r in second["tech_spec"]["revisions"]] == [["G4 반려: 첫 번째"], ["QA 결함 EXP-01 빈 제목:"]]
