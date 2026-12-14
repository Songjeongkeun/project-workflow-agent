"""배포 이력: 배포가 끝날 때마다 번호를 올리고 그때의 기획서·API 명세서·QA 보고서 사본을 남겨 GitHub 릴리스와 Notion에 쌓는다."""

import config
from agents import AGENTS, stubs
from conftest import write_planning_pdf
from db import fetch_all, fetch_one, get_connection, update
from integrations import github
from integrations.mcp_client import McpError
from services import controller, notify, releases
from test_api import client, login, ok  # noqa: F401
from test_notify import FakeNotion, run_to_done


def _deploy(client, monkeypatch, tmp_path, notion=True):  # noqa: F811
    """기획서·API 명세서·QA 보고서 PDF가 있는 상태로 실행 하나를 배포까지 끝낸다. (프로젝트 ID, 실행 ID)"""
    if notion:
        monkeypatch.setattr(config, "NOTION_TOKEN", "ntn_test")
        monkeypatch.setattr(config, "NOTION_PARENT_PAGE", "https://www.notion.so/Orbit-0123456789abcdef0123456789abcdef")
    report = tmp_path / "qa.pdf"
    report.write_bytes(b"%PDF qa")
    monkeypatch.setitem(AGENTS, "qa", lambda ctx, sha: {**stubs.qa(ctx, sha), "report_path": str(report), "summary": "QA 결함 0건"})

    kim, lee, choi = (login(client, u) for u in ("kim", "lee", "choi"))
    pid = ok(client.post("/api/projects", json={"name": "회의실 예약"}, headers=kim), 201)["id"]
    for login_id, role in (("lee", "designer"), ("park", "developer"), ("choi", "deployer")):
        ok(client.post(f"/api/projects/{pid}/members", json={"login_id": login_id, "roles": [role]}, headers=kim), 201)
    write_planning_pdf(config.DATA_DIR, pid)  # A01이 만든 기획서 PDF (최신 기획서 것)
    api = config.DATA_DIR / "code_agent" / "outputs" / f"p{pid}_api_spec.pdf"  # A03이 만든 API 명세서 PDF
    api.parent.mkdir(parents=True, exist_ok=True)
    api.write_bytes(b"%PDF api")
    version = run_to_done(client, kim, lee, choi, pid)
    with get_connection() as conn:
        run = fetch_one(conn, "select * from runs where project_id = ? order by id desc limit 1", (pid,))
    return pid, run["id"], version


def test_deploy_records_release_with_document_copies(client, monkeypatch, tmp_path):  # noqa: F811
    pid, run_id, version = _deploy(client, monkeypatch, tmp_path)
    with get_connection() as conn:
        rel = fetch_one(conn, "select * from releases where run_id = ?", (run_id,))
        spec = fetch_one(conn, "select max(version) as v from artifact_versions where project_id = ? and kind = 'tech_spec'", (pid,))["v"]

    assert rel["number"] == 1 and rel["planning_version"] == version and rel["tech_spec_version"] == spec
    assert set(rel["files"]) == {f"기획서_v{version}.pdf", f"API_명세서_v{spec}.pdf", "QA_보고서.pdf"}
    folder = releases.folder(pid, 1)
    assert (folder / "QA_보고서.pdf").read_bytes() == b"%PDF qa"
    assert (folder / f"API_명세서_v{spec}.pdf").read_bytes() == b"%PDF api"
    assert rel["qa_summary"] == "QA 결함 0건" and rel["notes"] is None

    # 사본이라 원본 PDF가 바뀌어도 배포 기록은 그대로다
    (config.DATA_DIR / "code_agent" / "outputs" / f"p{pid}_api_spec.pdf").write_bytes(b"%PDF new")
    assert (folder / f"API_명세서_v{spec}.pdf").read_bytes() == b"%PDF api"

    # Notion: "배포 이력" 아래에 "배포 v1 · 날짜" 페이지, 사본 PDF 3개를 붙인다
    config.NOTIFY_ENABLED = True
    fake = FakeNotion()
    added = []
    fake.add_pdf = lambda page_id, name, content: added.append((fake.pages[page_id]["title"], name, content))
    notify.send_pending(sender=lambda to, text: None, notion=fake)
    page = next(p for p in fake.pages.values() if p["title"].startswith("배포 v1 · "))
    assert fake.pages[page["parent"]]["title"] == "배포 이력"
    assert f"기획서: 확정 v{version}" in page["markdown"] and f"API 명세서: v{spec}" in page["markdown"]
    assert sorted(n for t, n, _ in added if t == page["title"]) == sorted(rel["files"])
    assert (page["title"], "QA_보고서.pdf", b"%PDF qa") in added


def test_stale_planning_pdf_is_left_out(client, monkeypatch, tmp_path):  # noqa: F811
    """배포한 기획서 버전보다 새 기획서가 있으면 A01 PDF는 그 새 것이라 넣지 않고 참고에 적는다."""
    pid, run_id, version = _deploy(client, monkeypatch, tmp_path, notion=False)
    with get_connection() as conn:
        run = fetch_one(conn, "select * from runs where id = ?", (run_id,))
        conn.execute("delete from releases where run_id = ?", (run_id,))
        plan = controller.get_plan(conn, run["plan_id"])
        plan = {**plan, "input_versions": {"planning": {"version": version - 1}}}
        rel = releases.record(conn, run, plan, None)
    assert rel["number"] == 1 and not any(n.startswith("기획서") for n in rel["files"])
    assert "기획서 PDF 없음" in rel["notes"]


def test_next_deploy_gets_next_number(client, monkeypatch, tmp_path):  # noqa: F811
    """번호는 프로젝트의 마지막 배포 번호 + 1 (다른 프로젝트 번호와는 따로)."""
    pid, run_id, _ = _deploy(client, monkeypatch, tmp_path, notion=False)
    with get_connection() as conn:
        conn.execute("PRAGMA foreign_keys = OFF")  # 지난 배포 기록 하나를 흉내 낸다 (없는 실행 번호). 작업 시작 전에만 바꿀 수 있다
        run = fetch_one(conn, "select * from runs where id = ?", (run_id,))
        plan = controller.get_plan(conn, run["plan_id"])
        conn.execute("update releases set run_id = 999999, number = 4 where run_id = ?", (run_id,))
        rel = releases.record(conn, run, plan, None)
    assert rel["number"] == 5 and releases.folder(pid, 5).is_dir()


def test_github_release_with_pdfs(client, monkeypatch, tmp_path):  # noqa: F811
    pid, run_id, version = _deploy(client, monkeypatch, tmp_path, notion=False)
    monkeypatch.setattr(config, "PUBLISH_BRANCHES", True)
    with get_connection() as conn:
        update(conn, "projects", pid, repository="team/room")
    made, uploaded = [], []

    def create(repository, tag, sha, name, body):
        made.append((repository, tag, sha, name, body))
        return {"html_url": f"https://github.com/{repository}/releases/tag/{tag}", "upload_url": "u{?name}", "assets": []}

    monkeypatch.setattr(github, "create_release", create)
    monkeypatch.setattr(github, "upload_release_asset",
                        lambda rel, name, content, label=None: uploaded.append((label, content, name)))
    controller._publish_release(pid, run_id)

    with get_connection() as conn:
        rel = fetch_one(conn, "select * from releases where run_id = ?", (run_id,))
        step = fetch_one(conn, "select * from run_steps where run_id = ? order by id desc limit 1", (run_id,))
    [(repo, tag, sha, name, body)] = made
    assert (repo, tag, name) == ("team/room", "v1", "배포 v1") and sha == rel["sha"]
    assert f"기획서: 확정 v{version}" in body and "QA: QA 결함 0건" in body
    # GitHub는 파일 이름의 한글을 지우므로 영문 이름으로 올리고 한글 이름은 label로 붙인다
    assert sorted(label for label, _, _ in uploaded) == sorted(rel["files"])
    assert ("QA_보고서.pdf", b"%PDF qa", "qa_report.pdf") in uploaded
    assert all(name.isascii() for _, _, name in uploaded)
    assert rel["github_url"] == "https://github.com/team/room/releases/tag/v1" and rel["github_error"] is None
    assert step["agent"] == "A05" and step["summary"] == "배포 v1 기록 · GitHub 릴리스와 문서 PDF"
    assert step["links"] == [{"label": "릴리스 배포 v1", "url": rel["github_url"]}]


def test_github_release_failure_keeps_run_done(client, monkeypatch, tmp_path):  # noqa: F811
    pid, run_id, _ = _deploy(client, monkeypatch, tmp_path, notion=False)
    monkeypatch.setattr(config, "PUBLISH_BRANCHES", True)
    with get_connection() as conn:
        update(conn, "projects", pid, repository="team/room")

    def refuse(*a, **kw):
        raise McpError("릴리스를 만들지 못했습니다: 403 Resource not accessible")

    monkeypatch.setattr(github, "create_release", refuse)
    controller._publish_release(pid, run_id)
    with get_connection() as conn:
        rel = fetch_one(conn, "select * from releases where run_id = ?", (run_id,))
        run = fetch_one(conn, "select status from runs where id = ?", (run_id,))
        steps = fetch_all(conn, "select * from run_steps where run_id = ? order by id", (run_id,))
    assert run["status"] == "done" and rel["github_url"] is None and "403" in rel["github_error"]
    assert steps[-1]["status"] == "failed" and "GitHub 릴리스 못 만듦" in steps[-1]["summary"]


def test_no_repository_means_no_github_release(client, monkeypatch, tmp_path):  # noqa: F811
    pid, run_id, _ = _deploy(client, monkeypatch, tmp_path, notion=False)
    monkeypatch.setattr(config, "PUBLISH_BRANCHES", True)
    monkeypatch.setattr(github, "create_release", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("부르면 안 된다")))
    assert releases.publish_github(pid, run_id) is None


def test_asset_names_and_korean_date():
    assert releases.asset_name("기획서_v3.pdf") == "plan_v3.pdf"
    assert releases.asset_name("API_명세서_v2.pdf") == "api_spec_v2.pdf"
    assert releases.asset_name("QA_보고서.pdf") == "qa_report.pdf"
    # UTC 20:36은 한국 시간으로 다음 날 05:36
    assert releases.day("2026-12-14T20:36:29.123+00:00") == "2026-12-15"
    assert releases.day("2026-12-15T01:00:00.000+00:00") == "2026-12-15"
