"""에이전트 화면 API 테스트 (임시 에이전트 사용)."""

import subprocess

import config
from db import fetch_all, get_connection, now, update
from services import agent_screen, artifacts
from test_notify import client, login, ok  # noqa: F401  (client는 fixture)


def start(c):
    """G2를 기다리는 곳까지 진행한다."""
    kim, lee, park, choi = (login(c, u) for u in ("kim", "lee", "park", "choi"))
    pid = ok(c.post("/api/projects", json={"name": "회의실 예약"}, headers=kim), 201)["id"]
    for who, role in (("lee", "designer"), ("park", "developer"), ("choi", "deployer")):
        ok(c.post(f"/api/projects/{pid}/members", json={"login_id": who, "roles": [role]}, headers=kim), 201)
    ok(c.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "회의실 예약"}, headers=kim), 202)
    ask = ok(c.get(f"/api/projects/{pid}/run", headers=lee))["ask"]
    assert ask["kind"] == "G1" and ask["names"] == ["김기획"] and not ask["can_decide"] and "필수 질문" in ask["blocked"]
    q = ok(c.get(f"/api/projects/{pid}/messages", headers=kim))["questions"][0]
    ok(c.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "팀원", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(c.get(f"/api/projects/{pid}/planning", headers=kim))
    assert plan["target_users"] == ["팀원"] and plan["changed"] == [] and plan["has_pdf"] is False
    run_id = ok(c.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]
    assert ok(c.get(f"/api/projects/{pid}/run", headers=lee))["ask"]["kind"] == "scope"
    ok(c.post(f"/api/runs/{run_id}/scope-confirm", headers=lee))
    return pid, kim, lee, park, choi


def ask_of(c, pid, h):
    return ok(c.get(f"/api/projects/{pid}/run", headers=h))["ask"]


def approve(c, pid, h):
    ask = ask_of(c, pid, h)
    ok(c.post(f"/api/approvals/{ask['approval_id']}/approve", json={"target_hash": ask["target_hash"]}, headers=h))


def test_slack_request_is_shown_and_sent_again(client):  # noqa: F811
    pid, _, lee, park, _ = start(client)
    path = f"/api/projects/{pid}/remind"
    assert ask_of(client, pid, park)["slack"] is None  # 아직 보내지 않았다
    with get_connection() as conn:
        [row] = fetch_all(conn, "select * from notifications where event = 'g2_requested'")
        update(conn, "notifications", row["id"], status="sent", sent_at=now())
    ask = ask_of(client, pid, park)
    assert ask["agent"] == "A02" and ask["slack"]["names"] == ["이디자인"] and ask["slack"]["sent_at"]

    assert client.post(path, headers=park).status_code == 409  # 방금 보냈다
    with get_connection() as conn:  # 요청과 알림이 한 시간 전이었던 것으로 바꾼다
        conn.execute("update notifications set created_at = '2026-01-01T00:00:01' where id = ?", (row["id"],))
        conn.execute("update approval_requests set created_at = '2026-01-01T00:00:00' where gate = 'G2'")
    ok(client.post(path, headers=park), 202)
    assert client.post(path, headers=park).status_code == 409
    with get_connection() as conn:
        rows = fetch_all(conn, "select recipient, payload from notifications where event = 'g2_requested' order by id")
    assert len(rows) == 2 and rows[0] == rows[1]


def test_screens_code_request_and_test_question(client):  # noqa: F811
    pid, _, lee, park, choi = start(client)
    a02 = ok(client.get(f"/api/projects/{pid}/agents/A02", headers=lee))
    assert a02["screens"][0]["features"] and a02["features"][0]["criteria"]
    assert ok(client.get(f"/api/projects/{pid}/screen-images", headers=lee)) == {"images": {}}
    approve(client, pid, lee)

    # G4를 기다리는 동안: 개발 담당이 수정을 요청하면 A03부터 다시 하고 새 승인을 요청한다
    first = ask_of(client, pid, choi)
    assert first["kind"] == "G4" and first["agent"] == "A05"
    path = f"/api/projects/{pid}/agents/A03/messages"
    assert client.post(path, json={"body": "고쳐 줘"}, headers=choi).status_code == 403
    ok(client.post(path, json={"body": "취소할 때 한 번 더 물어봐 줘"}, headers=park), 202)
    assert ask_of(client, pid, choi)["approval_id"] != first["approval_id"]
    a03 = ok(client.get(f"/api/projects/{pid}/agents/A03", headers=park))
    assert [m["body"] for m in a03["messages"] if m["sender"] == "user"] == ["취소할 때 한 번 더 물어봐 줘"]

    # 다시 검사: 같은 커밋이면 결과가 겹치지 않는다
    before = ok(client.get(f"/api/projects/{pid}/agents/A04", headers=park))["rounds"]
    ok(client.post(f"/api/projects/{pid}/agents/A04/retest", headers=park), 202)
    assert len(before) == 2 and ok(client.get(f"/api/projects/{pid}/agents/A04", headers=park))["rounds"] == before
    ok(client.post(f"/api/projects/{pid}/agents/A04/messages", json={"body": "다 통과했어?"}, headers=park))
    assert ok(client.get(f"/api/projects/{pid}/agents/A04", headers=park))["messages"][-1]["body"].startswith("마지막 검사")

    # 질문은 개발·배포 담당만, 1,000자까지, 한 프로젝트에 한 번에 하나만 (유료 모델 호출)
    ask = f"/api/projects/{pid}/agents/A04/messages"
    assert client.post(ask, json={"body": "통과했어?"}, headers=lee).status_code == 403
    r = client.post(ask, json={"body": "가" * 1001}, headers=park)
    assert r.status_code == 400 and "1,000자" in r.json()["detail"]
    assert client.post(path, json={"body": "가" * 1001}, headers=park).status_code == 400  # A03 요청도 같은 제한
    from routers import runs
    runs._asking.add(pid)
    try:
        r = client.post(ask, json={"body": "통과했어?"}, headers=choi)
        assert r.status_code == 409 and "앞 질문" in r.json()["detail"]
    finally:
        runs._asking.discard(pid)
    ok(client.post(ask, json={"body": "통과했어?"}, headers=choi))  # 배포 담당도 묻는다

    approve(client, pid, choi)
    a05 = ok(client.get(f"/api/projects/{pid}/agents/A05", headers=lee))
    assert a05["approval"]["name"] == "최배포" and a05["check"] == "배포 확인 생략 (임시)" and a05["target"]["url"]
    assert client.post(path, json={"body": "또 고쳐 줘"}, headers=park).status_code == 409  # 이미 배포했다


def test_a03_gives_branch_url(client, monkeypatch):  # noqa: F811
    pid, _, lee, park, _ = start(client)
    approve(client, pid, lee)
    url = lambda: ok(client.get(f"/api/projects/{pid}/agents/A03", headers=park))["repository_url"]  # noqa: E731
    monkeypatch.setattr(config, "DEPLOY_REPOSITORY", "")
    assert url() is None  # 브랜치를 올리지 않는 설정
    monkeypatch.setattr(config, "PUBLISH_BRANCHES", True)
    assert url() is None  # 올릴 저장소가 없다
    monkeypatch.setattr(config, "DEPLOY_REPOSITORY", "team/shared")
    assert url() == f"https://github.com/team/shared/tree/p{pid}/A03/code_agent"
    with get_connection() as conn:
        update(conn, "projects", pid, repository="team/room-booking")
    assert url() == "https://github.com/team/room-booking/tree/A03/code_agent"


def test_developer_request_reaches_a03(client, monkeypatch):  # noqa: F811
    from agents import AGENTS, stubs

    pid, _, lee, park, _ = start(client)
    approve(client, pid, lee)
    got = []
    monkeypatch.setitem(AGENTS, "develop", lambda ctx: (got.extend(ctx["feedback"]), stubs.develop(ctx))[1])
    ok(client.post(f"/api/projects/{pid}/agents/A03/messages", json={"body": "글자를 키워 줘"}, headers=park), 202)
    assert got == ["개발 담당 요청: 글자를 키워 줘"]


def test_a03_gets_only_feedback_after_its_last_run(client, monkeypatch):  # noqa: F811
    """이미 반영한 요청은 다시 넘기지 않는다."""
    from agents import AGENTS, stubs

    pid, _, lee, park, _ = start(client)
    approve(client, pid, lee)
    calls = []
    monkeypatch.setitem(AGENTS, "develop", lambda ctx: (calls.append(list(ctx["feedback"])), stubs.develop(ctx))[1])
    ok(client.post(f"/api/projects/{pid}/agents/A03/messages", json={"body": "글자를 키워 줘"}, headers=park), 202)
    ok(client.post(f"/api/projects/{pid}/agents/A03/messages", json={"body": "버튼을 파랗게"}, headers=park), 202)
    assert calls == [["개발 담당 요청: 글자를 키워 줘"], ["개발 담당 요청: 버튼을 파랗게"]]


def test_code_diff(client, monkeypatch):  # noqa: F811
    pid, _, lee, park, _ = start(client)
    approve(client, pid, lee)
    root = config.DATA_DIR / "ws"
    root.mkdir(parents=True)
    monkeypatch.setattr(agent_screen, "workspace_dir", lambda _: root)

    def git(*args):
        return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()

    def commit(text):
        (root / "화면.txt").write_text(text, encoding="utf-8", newline="\n")
        git("add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "t")
        return git("rev-parse", "HEAD")

    git("init", "-q")
    (root / "same.py").write_text("x = 1\n", encoding="utf-8")
    base, sha = commit("a\nb\nc\n"), commit("a\nB\nc\n")
    with get_connection() as conn:
        artifacts.add_version(conn, pid, "tech_spec", {"tech_spec.json": artifacts.dumps({"base_sha": base})}, "A03")
        conn.execute("update runs set candidate_sha = ?", (sha,))

    files = ok(client.get(f"/api/projects/{pid}/agents/A03", headers=park))["files"]
    assert {f["path"]: f["changed"] for f in files} == {"same.py": False, "화면.txt": True}
    lines = ok(client.get(f"/api/projects/{pid}/code", params={"path": "화면.txt"}, headers=park))["lines"]
    assert [(x["kind"], x["no"], x["text"]) for x in lines] == [("", 1, "a"), ("del", 2, "b"), ("add", 2, "B"), ("", 3, "c")]
    assert ok(client.get(f"/api/projects/{pid}/code", params={"path": "same.py"}, headers=park))["lines"][0]["text"] == "x = 1"
    assert client.get(f"/api/projects/{pid}/code", params={"path": "../orbit.db"}, headers=park).status_code == 404


def test_question_history_is_clipped(client):  # noqa: F811
    """A04에 함께 보내는 지난 대화는 최근 12개, 하나당 500자까지 (긴 글이 질문마다 비용을 늘리지 않게)."""
    pid, kim, lee, park, choi = start(client)
    approve(client, pid, lee)
    with get_connection() as conn:
        project = {"id": pid}
        run = fetch_all(conn, "select * from runs where project_id = ? order by id desc limit 1", (pid,))[0]
        for i in range(15):
            agent_screen.say(conn, pid, run["id"], "A04", None, f"{i}" + "나" * 2000)
        report = agent_screen.test_report(conn, project, run)
    assert len(report["history"]) == 12
    assert all(len(h) < 600 for h in report["history"]) and report["history"][-1].startswith("A04: 14")
