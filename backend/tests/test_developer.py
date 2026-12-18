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


def test_rework_failure_reason_starts_with_short_line(workspace, monkeypatch):
    long_note = "[쓰기 권한 필요] frontend/src/styles.css를 계획에 추가해 주세요. 원인은 " + "긴 설명 " * 100
    monkeypatch.setattr(
        a03_developer, "revise_code",
        lambda *a, **kw: ({"summary": "못 고쳤다", "unresolved": [long_note, "수정안: body에 overflow-wrap 추가"]},
                          {"changed_files": [], "scope_violations": [], "entry_warnings": [], "tests": None}),
    )
    with pytest.raises(Exception) as e:
        a03_developer.develop(ctx(["AC-003 실패: 긴 제목이 화면을 넘친다"]))
    head, detail = str(e.value).split("\n\n", 1)
    # 첫 줄은 짧은 이유, 빈 줄 뒤에 모델이 남긴 글 전체 (화면이 접어서 보여 준다)
    assert head == "수정 요청을 받았지만 고친 파일이 없습니다. 계획에 없는 파일을 고쳐야 해서 멈췄습니다: frontend/src/styles.css"
    assert long_note.strip() in detail and "수정안: body에 overflow-wrap 추가" in detail


def test_rework_makes_requested_new_file_and_retries_once(workspace, monkeypatch):
    (workspace / "frontend").mkdir()
    calls = []

    def fake_revise(request, spec, plan, root, **kw):
        calls.append(request)
        if len(calls) == 1:  # 첫 번째: 새 파일이 필요하다며 아무것도 못 고침
            return ({"summary": "못 고쳤다", "unresolved": [
                        "[쓰기 권한 필요] frontend/src/styles.css를 계획에 추가해 주세요.",
                        "frontend/node_modules/x.js, ../out.py, Dockerfile.css, .github/a.py는 만들면 안 된다"]},
                    {"changed_files": [], "scope_violations": [], "entry_warnings": [], "tests": None})
        css = workspace / "frontend" / "src" / "styles.css"
        assert css.exists() and css.read_bytes() == b""  # 빈 파일로 만들어 두었다
        css.write_text("body { overflow-wrap: anywhere; }\n", encoding="utf-8")
        return {"summary": "고쳤다", "unresolved": []}, {"changed_files": ["frontend/src/styles.css"], "scope_violations": [], "entry_warnings": [], "tests": None}

    monkeypatch.setattr(a03_developer, "revise_code", fake_revise)
    out = a03_developer.develop(ctx(["AC-003 실패: 긴 제목이 화면을 넘친다"]))

    assert len(calls) == 2 and "frontend/src/styles.css" in calls[1]
    assert "새 파일 1개를 만들고 다시 수정" in out["summary"]
    assert not (workspace / "frontend" / "node_modules").exists() and not (workspace / ".github").exists()
    assert "frontend/src/styles.css" in gitops.git(workspace, "show", "--name-only", "--format=", "HEAD")


def test_rework_removes_empty_new_file_when_retry_changes_nothing(workspace, monkeypatch):
    (workspace / "frontend").mkdir()
    head = gitops.git(workspace, "rev-parse", "HEAD")
    calls = []

    def fake_revise(request, spec, plan, root, **kw):
        calls.append(request)
        return ({"summary": "못 고쳤다", "unresolved": ["[쓰기 권한 필요] frontend/src/styles.css가 필요합니다."]},
                {"changed_files": ["frontend/src/styles.css"] if len(calls) == 2 else [], "scope_violations": [], "entry_warnings": [], "tests": None})

    monkeypatch.setattr(a03_developer, "revise_code", fake_revise)
    with pytest.raises(Exception, match="계획에 없는 파일을 고쳐야 해서 멈췄습니다: frontend/src/styles.css"):
        a03_developer.develop(ctx(["AC-003 실패"]))
    assert len(calls) == 2  # 다시 고치기는 한 번뿐
    assert not (workspace / "frontend" / "src" / "styles.css").exists()  # 빈 파일은 남기지 않는다
    assert gitops.git(workspace, "rev-parse", "HEAD") == head


def test_rework_failure_reason_cuts_long_first_sentence():
    reason = a03_developer._no_change_reason(["가" * 300, "두 번째 메모"], "")
    head = reason.split("\n\n")[0]
    assert head.endswith("… 외 1건") and len(head) < 160
    assert a03_developer._no_change_reason([], "") == "수정 요청을 받았지만 고친 파일이 없습니다. 이유를 남기지 않았습니다."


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


def test_screen_plan_adds_design_text_from_a02(tmp_path, monkeypatch):
    monkeypatch.setattr(a03_developer, "DESIGN_TEXT_DIR", tmp_path)
    plan = {"screens": [{"screen_id": "SCR-001"}]}
    only_json = a03_developer._screen_plan({"project_id": 3, "screen_plan": plan})
    assert only_json == '{"screens": [{"screen_id": "SCR-001"}]}'  # A02 텍스트가 없으면 JSON만

    folder = tmp_path / "p3_UI"
    folder.mkdir()
    (folder / "SCR-001.txt").write_text("로그인 버튼은 파란색", encoding="utf-8")
    (folder / "design_result.json").write_text("{}", encoding="utf-8")
    text = a03_developer._screen_plan({"project_id": 3, "screen_plan": plan})

    assert text.startswith(only_json + "\n\n=== 페이지별 디자인 텍스트")
    assert "[디자인 페이지: SCR-001.txt]\n로그인 버튼은 파란색" in text
    assert "design_result" not in text
    assert text.endswith(a03_developer.DESIGN_TEXT_NOTE)  # Figma 이미지 주소·참고 코드를 그대로 쓰지 말라는 안내
    assert "사용 안내" not in only_json
    assert a03_developer._screen_plan({"project_id": 3, "screen_plan": None}) is None


def test_new_build_drops_unused_plan_file_and_fills_empty_init(workspace, monkeypatch):
    """계획 모델이 넣은 '사용하지 않음' 파일은 빼고, 코드 모델이 건너뛴 빈 __init__.py는 Orbit이 만든다."""
    plan = {"tasks": [{"id": "T1", "files": [
        {"path": "app.py", "action": "modify", "purpose": "서버"},
        {"path": "tests/__init__.py", "action": "create", "purpose": "tests 패키지 표시"},
        {"path": "screen.jsx.md", "action": "create", "purpose": "사용하지 않음"},
        {"path": "clean.py", "action": "modify", "purpose": "사용하지 않는 import 정리"},
    ]}]}
    seen = {}
    monkeypatch.setattr(a03_developer, "generate_tech_spec", lambda planning, previous=None, **kw: (SPEC, []))
    monkeypatch.setattr(a03_developer, "plan_work", lambda spec, planning, **kw: (plan, []))

    def fake_write(work_plan, spec, planning, root, **kw):
        paths = [f["path"] for t in work_plan["tasks"] for f in t["files"]]
        seen["paths"] = paths
        (workspace / "app.py").write_text("print('v2')\n", encoding="utf-8")
        (workspace / "clean.py").write_text("x = 1\n", encoding="utf-8")
        missing = ["tests/__init__.py"]  # 코드 모델이 빈 __init__.py만 건너뛰었다
        return {"summary": "썼다"}, {"planned_files": sorted(paths), "written_files": ["app.py", "clean.py"], "missing_files": missing,
                                    "scope_violations": [], "ac_not_referenced": [], "entry_warnings": []}

    monkeypatch.setattr(a03_developer, "write_code", fake_write)
    c = {**ctx([]), "candidate_sha": None, "tech_spec": None}
    out = a03_developer.develop(c)

    assert "screen.jsx.md" not in seen["paths"] and "clean.py" in seen["paths"]
    assert (workspace / "tests" / "__init__.py").read_text(encoding="utf-8") == ""
    assert "계획에서 쓰지 않는 파일 뺌: screen.jsx.md" in out["summary"]
    assert "빈 파일을 Orbit이 만듦: tests/__init__.py" in out["summary"]
    assert gitops.git(workspace, "show", f"{out['candidate_sha']}:tests/__init__.py") == ""


def test_missing_real_file_still_fails(tmp_path):
    report = {"missing_files": ["tests/__init__.py", "app/main.py", "../outside/__init__.py"], "written_files": ["a.py"]}
    made = a03_developer._fill_empty_files(tmp_path / "ws", report)
    assert made == ["tests/__init__.py"]
    assert report["missing_files"] == ["app/main.py", "../outside/__init__.py"]
    assert report["written_files"] == ["a.py", "tests/__init__.py"]
    assert not (tmp_path / "outside").exists()


def _new_build(workspace, monkeypatch, plan, writes):
    """새로 만드는 실행. writes는 write_code를 부를 때마다 쓸 파일 목록 (부른 차례대로). 받은 계획·안내를 calls에 남긴다."""
    calls = []
    monkeypatch.setattr(a03_developer, "generate_tech_spec", lambda planning, previous=None, **kw: (SPEC, []))
    monkeypatch.setattr(a03_developer, "plan_work", lambda spec, planning, **kw: (plan, []))

    def fake_write(work_plan, spec, planning, root, trace=None, **kw):
        paths = sorted({f["path"] for t in work_plan["tasks"] for f in t["files"]} | {"README.md"})
        calls.append({"paths": paths, "contract": kw.get("execution_contract") or ""})
        done = writes[len(calls) - 1]
        for p in done:
            (workspace / p).parent.mkdir(parents=True, exist_ok=True)
            (workspace / p).write_text(f"# {p} AC-001\n", encoding="utf-8")
            trace.append({"tool": "write_file", "arguments": {"path": p, "content": "x" * 10}, "result": "저장함", "ok": True})
        trace.append({"tool": "read_file", "arguments": {"path": "app.py"}, "result": "비밀 내용", "ok": True})
        return {"summary": f"{len(calls)}번째", "unresolved": []}, {
            "planned_files": paths, "written_files": sorted(done),
            "missing_files": [p for p in paths if not (workspace / p).is_file()],
            "scope_violations": [], "ac_not_referenced": ["AC-001"] if len(calls) == 1 else [], "entry_warnings": [],
        }

    monkeypatch.setattr(a03_developer, "write_code", fake_write)
    return calls


DEPLOY = ["Dockerfile", ".dockerignore", "requirements.txt"]


def test_missing_and_stale_files_are_written_in_second_pass(workspace, monkeypatch):
    """모델이 일찍 끝내 빠진 파일(tests/test_a.py)과 예전 코드가 그대로 남은 파일(app.py)만 남긴 계획으로 한 번 더 쓴다."""
    plan = {"tasks": [
        {"id": "T1", "files": [{"path": "app.py", "action": "modify", "purpose": "서버"}]},
        {"id": "T2", "files": [{"path": "tests/test_a.py", "action": "create", "purpose": "테스트"},
                               {"path": "web.py", "action": "create", "purpose": "화면"}]},
    ]}
    calls = _new_build(workspace, monkeypatch, plan, [["web.py", "README.md", *DEPLOY], ["app.py", "tests/test_a.py"]])
    out = a03_developer.develop({**ctx([]), "candidate_sha": None, "tech_spec": None})

    assert len(calls) == 2
    assert calls[1]["paths"] == ["README.md", "app.py", "tests/test_a.py"]
    assert "아직 없는 파일: tests/test_a.py" in calls[1]["contract"] and "그대로 남은 파일 (이번 명세에 맞게 다시 써야 함): app.py" in calls[1]["contract"]
    assert "남은 파일 2개를 다시 써서 채움" in out["summary"] and "예전 코드" not in out["summary"]
    assert "코드에서 찾지 못한 완료 조건" not in out["summary"]  # 두 번째에 쓴 파일에 AC-001이 있다

    state = a03_developer.STATE_DIR / "run7"
    import json
    report = json.loads((state / "report.json").read_text(encoding="utf-8"))
    assert report["missing_files"] == [] and {"app.py", "tests/test_a.py", "web.py"} <= set(report["written_files"])
    trace = json.loads((state / "code_trace.json").read_text(encoding="utf-8"))
    assert trace[0] == {"tool": "write_file", "ok": True, "path": "web.py", "chars": 10, "result": "저장함"}
    assert trace[-1] == {"tool": "read_file", "ok": True, "path": "app.py", "result_chars": 5}  # 읽은 내용은 남기지 않는다
    assert json.loads((state / "code_rest_result.json").read_text(encoding="utf-8"))["summary"] == "2번째"


def test_still_missing_after_second_pass_fails_and_stale_is_shown(workspace, monkeypatch):
    """두 번째에도 안 쓴 예전 파일은 요약에 보이고, 여전히 없는 파일이 있으면 실패한다. 기록은 남는다."""
    plan = {"tasks": [{"id": "T1", "files": [{"path": "app.py", "action": "modify", "purpose": "서버"},
                                             {"path": "tests/test_a.py", "action": "create", "purpose": "테스트"}]}]}
    _new_build(workspace, monkeypatch, plan, [["README.md", *DEPLOY], []])
    with pytest.raises(Exception, match="계획한 파일을 다 만들지 못했습니다: tests/test_a.py"):
        a03_developer.develop({**ctx([]), "candidate_sha": None, "tech_spec": None})
    assert (a03_developer.STATE_DIR / "run7" / "code_rest_trace.json").is_file()

    # 빠진 파일이 없고 예전 파일만 남으면 통과하되 요약에 보인다
    (workspace / "tests").mkdir(exist_ok=True)
    (workspace / "tests" / "test_a.py").write_text("x\n", encoding="utf-8")
    gitops.git(workspace, "add", "-A")
    gitops.git(workspace, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "tests")
    _new_build(workspace, monkeypatch, plan, [["README.md", *DEPLOY], []])
    out = a03_developer.develop({**ctx([]), "candidate_sha": None, "tech_spec": None})
    assert "예전 코드 그대로 둔 파일: app.py, tests/test_a.py" in out["summary"]


def test_retry_with_same_plan_only_refills_missing_files(workspace, monkeypatch):
    """지난 명세·계획을 그대로 쓰는 다시 시도는 예전 코드가 같은 계획의 것이라 빠진 파일만 다시 쓴다."""
    plan = {"tasks": [{"id": "T1", "files": [{"path": "app.py", "action": "modify", "purpose": "서버"},
                                             {"path": "web.py", "action": "create", "purpose": "화면"}]}]}
    calls = _new_build(workspace, monkeypatch, plan, [["README.md", *DEPLOY], ["web.py"]])
    c = {**ctx([]), "tech_spec": {**SPEC, "work_plan": plan, "planned_paths": [], "spec_problems": [], "base_sha": "b" * 40}}
    out = a03_developer.develop(c)
    assert calls[1]["paths"] == ["README.md", "web.py"]  # app.py(예전 코드)는 다시 쓰지 않는다
    assert "남은 파일 1개를 다시 써서 채움" in out["summary"]


def test_compose_keeps_data_volume_across_redeploys():
    """배포할 때마다 컨테이너를 새로 만들므로 DB 폴더를 이름 있는 볼륨에 붙여 데이터가 남게 한다."""
    import yaml

    cfg = yaml.safe_load(a03_developer.COMPOSE)
    assert cfg["services"]["app"]["volumes"] == [f"data:{a03_developer.DATA_DIR}"]
    assert "data" in cfg["volumes"] and not (cfg["volumes"]["data"] or {}).get("driver_opts")  # 서버 폴더를 붙이지 않는다
    # A03에게 DB를 그 폴더에 두라고 알린다
    assert a03_developer.DATA_DIR in a03_developer.ORBIT_CONTRACT


def test_contract_asks_for_tab_icon():
    """아이콘이 없으면 브라우저가 /favicon.ico를 요청해 404가 나고 QA가 매번 결함으로 잡는다."""
    assert '<link rel="icon"' in a03_developer.ORBIT_CONTRACT
