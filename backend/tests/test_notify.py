"""Slack 알림 테스트. 진짜 Slack에는 보내지 않고, 보내기 함수를 가짜로 바꿔 시험한다.

    pytest -q tests/test_notify.py
"""

import pytest
from fastapi.testclient import TestClient

import config
from agents import AGENTS, stubs
from db import fetch_all, get_connection, init_db, insert, update
from main import app
from conftest import write_planning_pdf
from services import artifacts, notify, notion_docs, sessions

PW = "test-pw"
SLACK = {"kim": "U_KIM", "lee": "U_LEE", "park": "U_PARK", "choi": "U_CHOI"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "orbit.db")
    monkeypatch.setattr(config, "WORKSPACE_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr(config, "NOTIFY_ENABLED", False)    # 서버의 작업자는 보내지 않는다 (테스트가 직접 부른다)
    monkeypatch.setattr(config, "PUBLISH_BRANCHES", False)  # 테스트는 GitHub에 올리지 않는다
    monkeypatch.setattr(config, "AGENT_INLINE", True)  # 에이전트를 요청 안에서 바로 실행
    # .env에서 실제 A01~A04를 켜 두어도 테스트는 임시 에이전트 (실제 API를 부르지 않게)
    for name in ("plan", "propose_scope", "design", "develop", "test", "answer", "qa"):
        monkeypatch.setitem(AGENTS, name, getattr(stubs, name))
    monkeypatch.setattr(config, "APP_URL", "http://localhost:5173")  # 서버 .env의 주소와 상관없이 고정
    monkeypatch.setattr(config, "DEPLOY_HOST", "localhost")
    monkeypatch.setattr(config, "SLACK_CHANNEL_ID", "C_TEAM")
    monkeypatch.setattr(config, "SLACK_BOT_TOKEN", "xoxb-secret-token")
    monkeypatch.setattr(config, "NOTION_TOKEN", "")          # Notion은 따로 켜는 테스트에서만
    init_db()
    with get_connection() as conn:
        for login_id, name in (("kim", "김기획"), ("lee", "이디자인"), ("park", "박개발"), ("choi", "최배포")):
            uid = sessions.create_user(conn, login_id, PW, name)
            update(conn, "users", uid, slack_user_id=SLACK[login_id])
    with TestClient(app) as c:
        yield c


def login(c, login_id: str) -> dict:
    r = c.post("/api/auth/login", json={"login_id": login_id, "password": PW})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def ok(r, status: int = 200):
    assert r.status_code == status, r.text
    return r.json()


def sent_events() -> list[tuple[str, str]]:
    """쌓인 알림 (이벤트, 받는 곳) 목록."""
    with get_connection() as conn:
        rows = fetch_all(conn, "select event, recipient from notifications where channel = 'slack' order by id")
    return [(r["event"], r["recipient"]) for r in rows]


def test_events_follow_the_run(client):
    kim, lee, choi = (login(client, u) for u in ("kim", "lee", "choi"))
    pid = ok(client.post("/api/projects", json={"name": "회의실 예약"}, headers=kim), 201)["id"]
    for login_id, role in (("lee", "designer"), ("park", "developer"), ("choi", "deployer")):
        ok(client.post(f"/api/projects/{pid}/members", json={"login_id": login_id, "roles": [role]}, headers=kim), 201)

    # A01 초안 두 번 (설명, 답변) → 기획 담당에게 두 번
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "회의실 예약"}, headers=kim), 202)
    q = [q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open"][0]
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "우리 팀원", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    run_id = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]

    # 범위 확인 → G2 반려 → G2 승인 → A03 → G4 승인 → 배포 완료
    ok(client.post(f"/api/runs/{run_id}/scope-confirm", headers=lee))
    aid = ok(client.get(f"/api/projects/{pid}/run", headers=lee))["waiting"]["approval_id"]
    g2 = ok(client.get(f"/api/approvals/{aid}", headers=lee))
    ok(client.post(f"/api/approvals/{aid}/reject", json={"target_hash": g2["target_hash"], "comment": "취소 버튼이 없어요."}, headers=lee))
    aid = ok(client.get(f"/api/projects/{pid}/run", headers=lee))["waiting"]["approval_id"]
    g2 = ok(client.get(f"/api/approvals/{aid}", headers=lee))
    ok(client.post(f"/api/approvals/{aid}/approve", json={"target_hash": g2["target_hash"]}, headers=lee))
    aid = ok(client.get(f"/api/projects/{pid}/run", headers=choi))["waiting"]["approval_id"]
    g4 = ok(client.get(f"/api/approvals/{aid}", headers=choi))
    ok(client.post(f"/api/approvals/{aid}/approve", json={"target_hash": g4["target_hash"]}, headers=choi))
    assert ok(client.get(f"/api/projects/{pid}/run", headers=kim))["status"] == "done"

    assert sent_events() == [
        ("member_joined", "U_LEE"), ("member_joined", "U_PARK"), ("member_joined", "U_CHOI"),  # 초대된 멤버
        ("a01_done", "U_KIM"),                                 # 첫 초안만
        ("scope_waiting", "U_LEE"),                             # Figma 범위 확인
        ("g2_requested", "U_LEE"),                              # G2
        ("g2_requested", "U_LEE"),                              # 다시 만든 G2
        ("g4_requested", "U_CHOI"),                             # G4: 배포 담당
        ("deployed", "U_CHOI"), ("deployed", "C_TEAM"),         # 배포 완료: 배포 담당과 채널
    ]

    # 메시지에는 요약과 링크만: 요구사항 원문(답변 "우리 팀원")은 들어가지 않는다
    with get_connection() as conn:
        texts = [r["payload"]["text"] for r in fetch_all(conn, "select payload from notifications")]
    assert all("우리 팀원" not in t for t in texts)
    assert any(f"<http://localhost:5173/projects/{pid}/agents/A02|화면 확인하기>" in t for t in texts)

    # 보내기: 켜고 가짜 보내기 함수로 모두 보낸다
    config.NOTIFY_ENABLED = True
    got = []
    assert notify.send_pending(sender=lambda to, text: got.append(to)) == 10
    assert len(got) == 10
    assert notify.send_pending(sender=lambda to, text: got.append(to)) == 0  # 이미 보낸 것은 다시 안 보낸다


def test_failure_is_retried_later_and_token_is_hidden(client):
    with get_connection() as conn:
        uid = fetch_all(conn, "select id from users where login_id = 'kim'")[0]["id"]
        pid = insert(conn, "projects", name="p", created_by=uid)
        mid = insert(conn, "project_members", project_id=pid, user_id=uid, invited_by=uid)
        insert(conn, "member_roles", member_id=mid, role="planner", assigned_by=uid)
        assert notify.enqueue(conn, pid, "test", "k1", "안녕", roles=("planner",)) == 1
        assert notify.enqueue(conn, pid, "test", "k1", "안녕", roles=("planner",)) == 0  # 같은 키는 한 번만

    config.NOTIFY_ENABLED = True

    def broken(to, text):
        raise RuntimeError("invalid_auth for xoxb-secret-token")

    assert notify.send_pending(sender=broken) == 0
    with get_connection() as conn:
        [row] = fetch_all(conn, "select * from notifications")
    assert row["status"] == "failed" and row["attempts"] == 1
    assert "xoxb-secret-token" not in row["last_error"]  # 토큰은 DB에 남지 않는다
    assert row["next_try_at"] > row["created_at"]          # 바로 다시 보내지 않고 나중에

    # 아직 다음 시도 시각 전이라 보내지 않는다
    assert notify.send_pending(sender=lambda to, text: None) == 0
    # 시각이 지나면 다시 보내고 sent가 된다
    with get_connection() as conn:
        update(conn, "notifications", row["id"], next_try_at=row["created_at"])
    assert notify.send_pending(sender=lambda to, text: None) == 1


class FakeNotion:
    """integrations.notion 대신 쓰는 가짜. 만든 페이지와 바꾼 내용을 기억한다."""

    page_id_of = staticmethod(lambda value: "parent")
    is_missing = staticmethod(lambda e: "object_not_found" in str(e))

    def __init__(self):
        self.pages = {}   # id → {"parent", "title", "markdown"}
        self.fail_next = None

    def create_page(self, parent_id, title, intro=None, icon=None):
        pid = f"page{len(self.pages) + 1}"
        self.pages[pid] = {"parent": parent_id, "title": title, "markdown": None}
        return {"id": pid, "url": f"https://notion.so/{pid}"}

    def replace_markdown(self, page_id, markdown):
        if self.fail_next:
            error, self.fail_next = self.fail_next, None
            raise RuntimeError(error)
        self.pages[page_id]["markdown"] = markdown

    def add_pdf(self, page_id, filename, content):
        self.pages[page_id]["pdf"] = filename

    def titled(self, title):
        return next(p for p in self.pages.values() if p["title"] == title)


def run_to_done(client, kim, lee, choi, pid):
    """설명 → 답변 → G1 확정 → 범위 확인 → G2 승인 → G4 승인 → 배포 완료."""
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "회의실 예약"}, headers=kim), 202)
    q = [q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open"][0]
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "우리 팀원", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    run_id = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]
    ok(client.post(f"/api/runs/{run_id}/scope-confirm", headers=lee))
    for headers in (lee, choi):  # G2, G4
        aid = ok(client.get(f"/api/projects/{pid}/run", headers=headers))["waiting"]["approval_id"]
        req = ok(client.get(f"/api/approvals/{aid}", headers=headers))
        ok(client.post(f"/api/approvals/{aid}/approve", json={"target_hash": req["target_hash"]}, headers=headers))
    assert ok(client.get(f"/api/projects/{pid}/run", headers=kim))["status"] == "done"
    return plan["version"]


def test_notion_pages_follow_the_run(client, monkeypatch):
    monkeypatch.setattr(config, "NOTION_TOKEN", "ntn_secret-token")
    monkeypatch.setattr(config, "NOTION_PARENT_PAGE", "https://www.notion.so/Orbit-0123456789abcdef0123456789abcdef")
    kim, lee, choi = (login(client, u) for u in ("kim", "lee", "choi"))
    pid = ok(client.post("/api/projects", json={"name": "회의실 예약"}, headers=kim), 201)["id"]
    for login_id, role in (("lee", "designer"), ("park", "developer"), ("choi", "deployer")):
        ok(client.post(f"/api/projects/{pid}/members", json={"login_id": login_id, "roles": [role]}, headers=kim), 201)
    version = run_to_done(client, kim, lee, choi, pid)

    with get_connection() as conn:
        rows = fetch_all(conn, "select event, recipient from notifications where channel = 'notion' order by id")
    assert [(r["event"], r["recipient"]) for r in rows] == [
        ("a01_done", "planning"), ("a01_done", "planning"),   # 초안 v1, v2
        ("g1_confirmed", "planning"),                         # 확정 v2
        ("a03_done", "tech_spec"), ("checks", "checks"), ("deployed", "deploy"),
        ("deployed", "release1"),                              # 배포 이력 v1
    ]

    config.NOTIFY_ENABLED = True
    write_planning_pdf(config.DATA_DIR, pid)  # A01이 만든 기획서 PDF
    api_pdf = config.DATA_DIR / "code_agent" / "outputs" / f"p{pid}_api_spec.pdf"  # A03이 만든 API 명세서 PDF
    api_pdf.parent.mkdir(parents=True, exist_ok=True)
    api_pdf.write_bytes(b"%PDF-")
    fake = FakeNotion()
    fake.fail_next = "rate_limited for ntn_secret-token"       # 처음 실제로 게시하는 것(확정 기획서)은 실패한다
    # Slack 9(초대 3 포함) + Notion 4 (초안 v1·v2는 더 새 확정본이 있어 건너뛰고, 확정본은 실패)
    assert notify.send_pending(sender=lambda to, text: None, notion=fake) == 13

    with get_connection() as conn:
        rows = fetch_all(conn, "select event, status, last_error from notifications where channel = 'notion' order by id")
        url = lambda: fetch_all(conn, "select external_url from artifact_versions where kind = 'planning' order by version desc limit 1")[0]["external_url"]
        assert [r["status"] for r in rows] == ["sent", "sent", "failed", "sent", "sent", "sent", "sent"]
        assert rows[0]["last_error"] == "더 새 내용이 있어 건너뜀"
        assert "ntn_secret-token" not in rows[2]["last_error"]   # 토큰은 기록에 남지 않는다
        assert url() is None

    # 프로젝트 페이지 하나 아래에 문서 페이지 네 개와 배포 이력. 배포 이력 아래에 배포마다 하위 페이지
    assert fake.titled("회의실 예약")["parent"] == "parent"
    assert sorted(p["title"] for p in fake.pages.values() if p["parent"] == "page1") == ["검사 결과", "기술 명세", "기획서와 완료 조건", "배포 기록", "배포 이력"]
    history = next(k for k, p in fake.pages.items() if p["title"] == "배포 이력")
    assert [p["title"][:7] for p in fake.pages.values() if p["parent"] == history] == ["배포 v1 ·"]
    assert "배포 확인: 배포 확인 생략 (임시)" in fake.titled("배포 기록")["markdown"]
    assert fake.titled("기술 명세")["pdf"] == "API_명세서.pdf" and "pdf" not in fake.titled("검사 결과")
    assert fake.titled("기획서와 완료 조건")["markdown"] is None

    # 시각이 지나면 다시 게시한다. 이미 만든 페이지에 쓰므로 페이지가 늘지 않는다
    with get_connection() as conn:
        update(conn, "notifications", fetch_all(conn, "select id from notifications where event = 'g1_confirmed'")[0]["id"], next_try_at="2000-01-01")
    assert notify.send_pending(sender=lambda to, text: None, notion=fake) == 1
    assert len(fake.pages) == 7
    assert f"확정 v{version}" in fake.titled("기획서와 완료 조건")["markdown"]
    assert fake.titled("기획서와 완료 조건")["pdf"] == "기획서.pdf"
    with get_connection() as conn:
        assert url() == "https://notion.so/page2"   # 기획서 화면의 [Notion 페이지] 링크


def test_user_text_cannot_ping_channel_or_fake_links(client):
    """프로젝트 이름·반려 의견 같은 글은 Slack 문법(<!channel>, <주소|글자>)으로 읽히지 않게 바꾼다. Orbit 링크는 그대로."""
    kim = login(client, "kim")
    pid = ok(client.post("/api/projects", json={"name": "<!channel> 긴급 & 공지"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "park", "roles": ["developer"]}, headers=kim), 201)  # 반려 알림을 받는 사람
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "회의실 예약"}, headers=kim), 202)
    q = [q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open"][0]
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "우리 팀원", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    rid = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]
    with get_connection() as conn:
        notify.rejected(conn, {"id": rid, "project_id": pid}, {"gate": "G4", "id": 1}, "<http://evil.example|Orbit에서 승인하기> <@U_LEE>")
        rows = {r["event"]: r["payload"]["text"] for r in fetch_all(conn, "select event, payload from notifications where channel = 'slack'")}

    first = rows["a01_done"]
    assert first.startswith("[&lt;!channel&gt; 긴급 &amp; 공지]") and "<!channel>" not in first
    assert "<http://localhost:5173/projects/" in first and "|기획서 확인하기>" in first  # Orbit 링크는 링크로 남는다

    rejected = rows["rejected"]
    assert "&lt;http://evil.example|Orbit에서 승인하기&gt; &lt;@U_LEE&gt;" in rejected
    assert "<http://evil" not in rejected and "<@U_LEE>" not in rejected
    assert notify.slack_link("http://x", "a|b>c") == "<http://x|a¦b&gt;c>"  # 링크 글자가 링크를 깨지 못한다


def test_notion_tech_spec_uses_spec_field_names():
    """A03 기술 명세의 실제 필드(components, apis, data_entities)로 Notion 문서를 채운다."""
    spec = {
        "components": [{"name": "도서 API", "role": "대여·반납 처리", "feature_ids": ["FEAT-001"]}],
        "apis": [{
            "method": "POST", "path": "/rentals", "purpose": "도서 대여", "request": "book_id", "response": "대여 기록",
            "errors": [{"condition": "이미 대여 중", "status": 409, "message": "대여 중인 도서입니다"}],
            "feature_ids": ["FEAT-001"], "linked_ac_ids": ["AC-001-01"],
        }],
        "data_entities": [{"name": "Rental", "fields": [{"name": "book_id", "data_type": "int", "is_required": True}], "feature_ids": ["FEAT-001"]}],
        "planned_paths": ["app/main.py"],
    }
    doc = notion_docs.tech_spec({"version": 2}, spec, "a" * 40, "http://orbit/p/1")
    assert "- **도서 API** 대여·반납 처리 (FEAT-001)" in doc
    assert "- `POST /rentals` 도서 대여 (FEAT-001, AC-001-01)" in doc
    assert "\t- 요청: book_id" in doc and "\t- 오류 409: 이미 대여 중 → 대여 중인 도서입니다" in doc
    assert "- **Rental** book_id(int, 필수) (FEAT-001)" in doc
    assert "- `app/main.py`" in doc and "(없음)" not in doc
    assert notion_docs.tech_spec({"version": 1}, {}, "b" * 40, "http://orbit/p/1").count("- (없음)") == 4


def test_stale_planning_pdf_is_not_used(client):
    """기획서를 새로 썼는데 PDF 만들기만 실패하면 예전 PDF가 남는다. 그 PDF는 Notion·깃·화면에 내보내지 않는다."""
    assert artifacts.planning_pdf(7) is None                     # PDF 없음
    write_planning_pdf(config.DATA_DIR, 7)
    assert artifacts.planning_pdf(7).read_bytes() == b"%PDF-1.4 plan"
    out = config.DATA_DIR / "planning_agent" / "outputs"
    (out / "p7_requirements.json").write_bytes(b'{"overview": {"name": "v2"}}')   # 요구사항만 새것
    assert artifacts.planning_pdf(7) is None
    write_planning_pdf(config.DATA_DIR, 7)
    (out / "p7_planning.pdf").write_bytes(b"%PDF- other")       # PDF가 기록과 다름
    assert artifacts.planning_pdf(7) is None
    (out / "p7_planning.review.json").write_text("{", encoding="utf-8")   # 기록을 못 읽음
    assert artifacts.planning_pdf(7) is None


def test_notion_tech_spec_shows_revisions():
    spec = {"apis": [], "revisions": [{"at": "2026-12-10 15:00", "requests": ["G4 반려: 메시지 수정"], "changed_files": ["app/loans.py"], "summary": "고쳤다"}]}
    doc = notion_docs.tech_spec({"version": 1}, spec, "a" * 40, "http://orbit/p/1")
    assert "## 반려 뒤 수정 내역" in doc and "- **수정 1** (2026-12-10 15:00) 고쳤다" in doc
    assert "\t- 요청: G4 반려: 메시지 수정" in doc and "\t- 바뀐 파일: `app/loans.py`" in doc
    assert "반려 뒤 수정 내역" not in notion_docs.tech_spec({"version": 1}, {"apis": []}, "a" * 40, "x")
