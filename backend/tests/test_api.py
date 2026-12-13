"""API 전체 흐름 테스트 (임시 에이전트 사용). 07 2장의 흐름을 그대로 따라간다.

    pytest -q
"""

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import config
from agents import AGENTS, stubs
from db import fetch_one, get_connection, init_db, insert, update
from main import app
from services import approvals, controller, notify, sessions
from workspace_server import guards
from workspace_server.record import record

PW = "test-pw"


@pytest.fixture
def client(tmp_path, monkeypatch):
    # 테스트마다 빈 DB와 빈 data 폴더를 쓴다
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "orbit.db")
    monkeypatch.setattr(config, "WORKSPACE_ROOT", tmp_path / "workspaces")  # 실제 작업 폴더를 건드리지 않는다
    monkeypatch.setattr(config, "NOTIFY_ENABLED", False)  # .env에서 켜 두었어도 테스트는 Slack에 보내지 않는다
    monkeypatch.setattr(config, "PUBLISH_BRANCHES", False)  # 테스트는 GitHub에 올리지 않는다
    monkeypatch.setattr(config, "AGENT_INLINE", True)  # 에이전트를 요청 안에서 바로 실행
    # .env에서 실제 A01~A06을 켜 두어도 테스트는 임시 에이전트 (실제 API를 부르지 않게)
    for name in ("plan", "propose_scope", "design", "develop", "test", "answer", "qa"):
        monkeypatch.setitem(AGENTS, name, getattr(stubs, name))
    # 서버 .env의 주소 값과 상관없이 같은 결과가 나오게 고정한다
    monkeypatch.setattr(config, "DEPLOY_HOST", "localhost")
    monkeypatch.setattr(config, "APP_URL", "http://localhost:5173")
    init_db()
    with get_connection() as conn:
        for login_id, name in (("kim", "김기획"), ("lee", "이디자인"), ("park", "박개발"), ("choi", "최배포"), ("out", "외부인")):
            sessions.create_user(conn, login_id, PW, name)
    with TestClient(app) as c:
        yield c


def login(c, login_id: str) -> dict:
    r = c.post("/api/auth/login", json={"login_id": login_id, "password": PW})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def ok(r, status: int = 200):
    assert r.status_code == status, r.text
    return r.json()


def err(r, status: int, text: str | None = None):
    """실패 응답 확인. text를 주면 detail 메시지에 그 글자가 들어 있는지도 본다."""
    assert r.status_code == status, r.text
    detail = r.json()["detail"]
    if text:
        assert text in detail, detail
    return detail


def test_auth_and_errors(client):
    assert ok(client.get("/api/health")) == {"status": "ok"}
    err(client.get("/api/me"), 401, "로그인이 필요")
    err(client.post("/api/auth/login", json={"login_id": "kim", "password": "x"}), 401, "아이디 또는 비밀번호")
    h = login(client, "kim")
    assert ok(client.get("/api/me", headers=h))["name"] == "김기획"
    ok(client.post("/api/auth/logout", headers=h))
    err(client.get("/api/me", headers=h), 401, "만료")
    err(client.get("/api/nope", headers=h), 404)


def test_full_flow(client):
    kim, lee, park, choi, out = (login(client, u) for u in ("kim", "lee", "park", "choi", "out"))

    # 프로젝트와 멤버
    pid = ok(client.post("/api/projects", json={"name": "회의실 예약"}, headers=kim), 201)["id"]
    err(client.get(f"/api/projects/{pid}", headers=out), 403, "멤버가 아닙니다")
    assert ok(client.get(f"/api/projects/{pid}/members", headers=kim))["gates_without_owner"] == ["G2", "G3", "G4"]
    for login_id, role in (("lee", "designer"), ("park", "developer"), ("choi", "deployer")):
        ok(client.post(f"/api/projects/{pid}/members", json={"login_id": login_id, "roles": [role]}, headers=kim), 201)
    err(client.post(f"/api/projects/{pid}/members", json={"login_id": "out", "roles": []}, headers=lee), 403, "만든 사람만")
    assert ok(client.get(f"/api/projects/{pid}/members", headers=lee))["gates_without_owner"] == []

    # 설명 → A01 → 질문
    err(client.get(f"/api/projects/{pid}/planning", headers=kim), 404, "초안이 없습니다")
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "팀원이 회의실을 예약하게 해 줘."}, headers=kim), 202)
    conv = ok(client.get(f"/api/projects/{pid}/messages", headers=kim))
    assert conv["processing"] is False and conv["summary"]["features"] == ["팀원이 회의실을 예약하게 해 줘."]
    [q] = [q for q in conv["questions"] if q["status"] == "open"]
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    assert plan["can_confirm"] is False and "필수 질문이 1개" in plan["blocked_reason"]
    assert ok(client.get(f"/api/projects/{pid}/run", headers=kim))["status"] == "waiting_input"

    # 답변 → 새 초안 → 확정
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "우리 팀원", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    assert plan["version"] == 2 and plan["can_confirm"] is True
    assert ok(client.get(f"/api/projects/{pid}/planning/evidence?field_path=release_scope.features[0]", headers=kim))["evidence"]
    err(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": 2, "hash": plan["hash"]}, headers=lee), 403, "기획 담당만")
    err(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": 1, "hash": plan["hash"]}, headers=kim), 409, "바뀌었습니다")
    run_id = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": 2, "hash": plan["hash"]}, headers=kim))["run_id"]
    err(client.post(f"/api/projects/{pid}/messages", json={"kind": "revision", "body": "고쳐 줘"}, headers=kim), 409, "변경 요청")

    # A02 범위 확인 → G2 반려 → G2 승인
    st = ok(client.get(f"/api/projects/{pid}/run", headers=lee))
    assert st["status"] == "waiting_input" and st["input"]["type"] == "scope_confirm" and st["input"]["can_confirm"]
    err(client.post(f"/api/runs/{run_id}/scope-confirm", headers=kim), 403)

    # 디자인 기준 CSS: 디자인 담당만, css 파일만, 100KB까지. 올리면 범위 확인 화면에 이름이 보인다
    css = {"file": ("base.css", ":root{--brand:#333}".encode())}
    err(client.post(f"/api/runs/{run_id}/style", files=css, headers=kim), 403)
    err(client.post(f"/api/runs/{run_id}/style", files={"file": ("a.txt", b"x")}, headers=lee), 400, "css 파일만")
    err(client.post(f"/api/runs/{run_id}/style", files={"file": ("big.css", b"a" * 100_001)}, headers=lee), 413)
    assert ok(client.post(f"/api/runs/{run_id}/style", files=css, headers=lee))["style"] == {"name": "base.css", "bytes": 19}
    assert ok(client.get(f"/api/projects/{pid}/agents/A02", headers=lee))["scope"]["style"]["name"] == "base.css"
    assert (config.DATA_DIR / "design_agent" / f"p{pid}_style.css").read_text(encoding="utf-8") == ":root{--brand:#333}"

    ok(client.post(f"/api/runs/{run_id}/scope-confirm", headers=lee))
    err(client.post(f"/api/runs/{run_id}/style", files=css, headers=lee), 409)  # 확인한 뒤에는 올릴 수 없다
    st = ok(client.get(f"/api/projects/{pid}/run", headers=lee))
    assert st["status"] == "waiting_approval" and st["waiting"]["gate"] == "G2" and st["waiting"]["can_decide"]
    inbox = ok(client.get("/api/approvals", headers=lee))["items"]
    assert [i["gate"] for i in inbox] == ["G2"]
    aid = inbox[0]["id"]
    g2 = ok(client.get(f"/api/approvals/{aid}", headers=lee))
    assert g2["g2"]["screens"] and g2["can_decide"]
    err(client.post(f"/api/approvals/{aid}/reject", json={"target_hash": g2["target_hash"], "comment": " "}, headers=lee), 400, "의견")
    err(client.post(f"/api/approvals/{aid}/approve", json={"target_hash": g2["target_hash"]}, headers=park), 403)
    err(client.post(f"/api/approvals/{aid}/approve", json={"target_hash": "old"}, headers=lee), 409, "바뀌었습니다")
    ok(client.post(f"/api/approvals/{aid}/reject", json={"target_hash": g2["target_hash"], "comment": "취소 버튼이 없어요."}, headers=lee))
    st = ok(client.get(f"/api/projects/{pid}/run", headers=lee))
    assert st["waiting"]["gate"] == "G2" and st["waiting"]["approval_id"] != aid  # A02가 다시 만들었다
    g2b = ok(client.get(f"/api/approvals/{st['waiting']['approval_id']}", headers=lee))
    ok(client.post(f"/api/approvals/{g2b['id']}/approve", json={"target_hash": g2b["target_hash"]}, headers=lee))

    # A03 → (G3 건너뜀) → A04 → A06(QA) → G4 → A05(배포와 배포 확인) → 완료
    st = ok(client.get(f"/api/projects/{pid}/run", headers=choi))
    assert st["waiting"]["gate"] == "G4"
    g4 = ok(client.get(f"/api/approvals/{st['waiting']['approval_id']}", headers=choi))
    assert g4["g4"]["sha"] == g4["target_hash"] and all(r["result"] == "pass" for r in g4["g4"]["results"])
    assert g4["g4"]["qa"]["defect_count"] == 0 and g4["g4"]["qa"]["security_status"] == "not_run"  # A06 QA (임시)
    qa_view = ok(client.get(f"/api/projects/{pid}/agents/A06", headers=choi))["qa"]
    assert qa_view["sha"] == g4["target_hash"] and qa_view["report_url"] is None
    ok(client.post(f"/api/approvals/{g4['id']}/approve", json={"target_hash": g4["target_hash"]}, headers=choi))
    st = ok(client.get(f"/api/projects/{pid}/run", headers=kim))
    assert st["status"] == "done" and st["deployment_url"] and [s["status"] for s in st["steps"]] == ["completed"] * 6

    detail = ok(client.get(f"/api/runs/{run_id}", headers=kim))
    assert detail["trace"]["sha"] == g4["target_hash"] and detail["trace"]["planning_version"] == 2
    assert [a["gate"] + a["decision"] for a in detail["approvals"]] == ["G1approve", "G2reject", "G2approve", "G4approve"]
    assert {t["phase"] for t in detail["test_results"]} == {"pre"}  # 배포 뒤에는 A05가 응답을 확인한다
    assert ok(client.get("/api/approvals?view=done", headers=lee))["items"][0]["decision"] == "approve"

    # 재배포: 같은 커밋으로 새 실행, G4부터
    runs = ok(client.get(f"/api/projects/{pid}/runs", headers=choi))
    assert runs["runs"][0]["can_redeploy"] is True
    err(client.post(f"/api/runs/{run_id}/redeploy", headers=kim), 403)
    re = ok(client.post(f"/api/runs/{run_id}/redeploy", headers=choi), 201)
    err(client.post(f"/api/runs/{run_id}/redeploy", headers=choi), 409, "진행 중인 실행")
    g4r = ok(client.get(f"/api/approvals/{re['approval_id']}", headers=choi))
    assert g4r["target_hash"] == g4["target_hash"]
    assert g4r["g4"]["qa"]["defect_count"] == 0  # QA 결과도 옮겨 왔다
    assert ok(client.get(f"/api/projects/{pid}/agents/A06", headers=choi))["qa"]["sha"] == g4["target_hash"]
    ok(client.post(f"/api/approvals/{g4r['id']}/approve", json={"target_hash": g4r["target_hash"]}, headers=choi))
    assert ok(client.get(f"/api/projects/{pid}/run", headers=kim))["status"] == "done"

    # 변경 요청: 새 초안 → 영향 분석 → G1 재승인 → 영향받은 단계만 다시 실행
    cid = ok(client.post(f"/api/projects/{pid}/change-requests", json={"text": "예약은 최대 2시간까지만 되게 해 줘."}, headers=kim), 201)["id"]
    assert ok(client.get(f"/api/projects/{pid}/change-requests", headers=kim))["change_requests"][0]["by"] == "김기획"
    cr = ok(client.get(f"/api/change-requests/{cid}", headers=kim))
    assert cr["status"] == "awaiting_approval" and sorted(cr["changed"]["added"]) == ["AC-002-01", "AC-002-02", "FEAT-002"]
    assert cr["reapproval"][0] == {"gate": "G1", "role": "planner", "status": "pending", "approval_id": cr["reapproval"][0]["approval_id"]}
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    assert plan["version"] == 3 and plan["status"] == "draft"
    new_run = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": 3, "hash": plan["hash"]}, headers=kim))["run_id"]
    assert ok(client.get(f"/api/change-requests/{cid}", headers=kim))["status"] == "rerunning"
    assert ok(client.get(f"/api/runs/{new_run}", headers=kim))["trace"]["change_request_id"] == cid
    with get_connection() as conn:  # 변경 요청으로 다시 하는 실행도 테스트 뒤에 QA를 거친다
        steps = fetch_one(conn, "select p.steps from runs r join run_plans p on p.id = r.plan_id where r.id = ?", (new_run,))["steps"]
    assert steps[-3:] == ["A04", "A06", "A05"]


def test_g1_reject_from_inbox_makes_new_draft(client):
    kim = login(client, "kim")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "할 일 목록을 만들어 줘."}, headers=kim), 202)
    [g1] = ok(client.get("/api/approvals", headers=kim))["items"]
    assert g1["gate"] == "G1"
    d = ok(client.get(f"/api/approvals/{g1['id']}", headers=kim))
    err(client.post(f"/api/approvals/{g1['id']}/approve", json={"target_hash": d["target_hash"]}, headers=kim), 400, "기획서 검토 화면")
    ok(client.post(f"/api/approvals/{g1['id']}/reject", json={"target_hash": d["target_hash"], "comment": "마감일도 넣어 줘."}, headers=kim))
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    assert plan["version"] == 2 and len(plan["features"]) == 2


def failing_test(ctx, phase, sha, url=None):
    """배포 전 검사에서 정상 조건이 늘 실패하는 A04."""
    results = [{"ac_id": c["id"], "result": "fail" if c["kind"] == "정상" else "pass"} for c in ctx["criteria"]]
    return {"sha": sha, "results": results, "summary": "실패"}


def _override_checks(client, pid, rid, kim, park):
    """실패한 조건을 직접 확인하고 통과로 바꾸기: 개발 담당만, 사유 필수, 실패한 조건만. 검사 결과와 실행 상태는 그대로다."""
    path = f"/api/projects/{pid}/agents/A04/override"
    last = ok(client.get(f"/api/projects/{pid}/agents/A04", headers=park))["rounds"][-1]
    failed = [ac for ac, r in last["results"].items() if r == "fail"]
    passed = next(ac for ac, r in last["results"].items() if r == "pass")
    err(client.post(path, json={"ac_id": failed[0], "reason": "봤음"}, headers=kim), 403)
    err(client.post(path, json={"ac_id": failed[0], "reason": " "}, headers=park), 400)
    err(client.post(path, json={"ac_id": passed, "reason": "봤음"}, headers=park), 409, "필수 완료 조건이 아닙니다")
    return failed


def not_run_test(ctx, phase, sha, url=None):
    """테스트가 아예 돌지 못한 A04 (예: 앱을 가져오다 오류). 조건은 모두 미실행이다."""
    results = [{"ac_id": c["id"], "result": "not_run"} for c in ctx["criteria"]]
    return {"sha": sha, "results": results, "summary": "배포 전 검사: 통과 0, 실패 0 - 실행 오류: ImportError app"}


def test_tests_that_did_not_run_can_be_fixed_or_confirmed(client, monkeypatch):
    """필수 조건이 모두 미실행이면: 이유에 그렇게 적고, A03에 실행 오류를 넘기고, 사람이 직접 확인해 통과로 볼 수도 있다."""
    monkeypatch.setattr(config, "FIX_RETRY_LIMIT", 3)
    monkeypatch.setitem(AGENTS, "test", not_run_test)
    kim, park = login(client, "kim"), login(client, "park")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "park", "roles": ["developer"]}, headers=kim), 201)
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "메모장"}, headers=kim), 202)
    q = next(q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open")
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "나", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    with get_connection() as conn:
        update(conn, "projects", pid, has_ui=0)
    rid = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]
    st = ok(client.get(f"/api/projects/{pid}/run", headers=park))
    assert st["status"] == "failed" and "테스트가 돌지 않았습니다" in st["failure"]["reason"]

    with get_connection() as conn:
        run = {**controller.get_run(conn, rid), "current_step": "A03"}
        feedback = controller._feedback(conn, run)
        required = controller._required_ids(conn, run)
    assert required and any("미실행" in f for f in feedback) and any("실행 오류: ImportError" in f for f in feedback)

    view = ok(client.get(f"/api/projects/{pid}/agents/A04", headers=park))
    assert all(c["required"] == (c["id"] in required) for f in view["features"] for c in f["criteria"])
    path = f"/api/projects/{pid}/agents/A04/override"
    for ac in sorted(required):
        ok(client.post(path, json={"ac_id": ac, "reason": "화면에서 직접 확인"}, headers=park))
    view = ok(client.get(f"/api/projects/{pid}/agents/A04", headers=park))
    assert view["ready"] is True
    # 미실행을 통과로 바꾼 것도 화면에 '직접 확인'으로 보인다 (실패만 보이면 '테스트가 돌지 않음'이 그대로 남는다)
    assert sorted(view["rounds"][-1]["confirmed"]) == sorted(required)

    ok(client.post(f"/api/projects/{pid}/agents/A04/confirm", headers=park))
    aid = ok(client.get(f"/api/projects/{pid}/run", headers=park))["waiting"]["approval_id"]
    g4 = ok(client.get(f"/api/approvals/{aid}", headers=park))["g4"]
    assert sorted(r["ac_id"] for r in g4["results"] if r.get("confirmed")) == sorted(required)


def reasoned_test(ctx, phase, sha, url=None):
    """정상 조건이 실패하고 이유를 남기는 A04. 통과한 조건의 이유는 버려야 한다."""
    results = [
        {"ac_id": c["id"], "result": "fail", "reason": "  두 번 저장되었습니다  "} if c["kind"] == "정상"
        else {"ac_id": c["id"], "result": "pass", "reason": "통과인데 이유가 붙음"}
        for c in ctx["criteria"]
    ]
    return {"sha": sha, "results": results, "summary": "실패"}


def test_test_failure_reasons_reach_screen_and_a03(client, monkeypatch):
    """A04가 남긴 실패 이유는 검사 화면과 A03 수정 요청에 같이 간다. 통과한 조건의 이유는 저장하지 않는다."""
    monkeypatch.setattr(config, "FIX_RETRY_LIMIT", 3)
    monkeypatch.setitem(AGENTS, "test", reasoned_test)
    kim, park = login(client, "kim"), login(client, "park")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "park", "roles": ["developer"]}, headers=kim), 201)
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "메모장"}, headers=kim), 202)
    q = next(q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open")
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "나", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    with get_connection() as conn:
        update(conn, "projects", pid, has_ui=0)
    rid = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]
    assert ok(client.get(f"/api/projects/{pid}/run", headers=park))["status"] == "failed"

    last = ok(client.get(f"/api/projects/{pid}/agents/A04", headers=park))["rounds"][-1]
    failed = sorted(ac for ac, r in last["results"].items() if r == "fail")
    assert failed and sorted(last["reasons"]) == failed  # 통과한 조건은 이유가 없다
    assert all(last["reasons"][ac] == "두 번 저장되었습니다" for ac in failed)

    with get_connection() as conn:
        run = {**controller.get_run(conn, rid), "current_step": "A03"}
        feedback = controller._feedback(conn, run)
    assert [f for f in feedback if "실패" in f] == [f"{ac} 실패: 두 번 저장되었습니다" for ac in failed]

    trace = ok(client.get(f"/api/runs/{rid}", headers=park))["test_results"]
    assert {t["ac_id"]: t["reason"] for t in trace if t["result"] == "fail"} == {ac: "두 번 저장되었습니다" for ac in failed}


def test_override_failed_criteria_resumes_run(client, monkeypatch):
    monkeypatch.setattr(config, "FIX_RETRY_LIMIT", 1)
    monkeypatch.setitem(AGENTS, "test", failing_test)
    kim, park = login(client, "kim"), login(client, "park")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "park", "roles": ["developer"]}, headers=kim), 201)
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "메모장"}, headers=kim), 202)
    q = next(q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open")
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "나", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    with get_connection() as conn:
        update(conn, "projects", pid, has_ui=0)
    rid = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]
    assert ok(client.get(f"/api/projects/{pid}/run", headers=park))["status"] == "failed"

    path = f"/api/projects/{pid}/agents/A04/override"
    confirm = f"/api/projects/{pid}/agents/A04/confirm"
    failed = _override_checks(client, pid, rid, kim, park)
    # 하나씩 바꾼다. 다 바꿔도 실행은 멈춘 그대로이고, 확정해야 G4로 넘어간다
    for ac in failed[:-1]:
        assert ok(client.post(path, json={"ac_id": ac, "reason": "화면에서 확인"}, headers=park)) == {"ready": False}
        err(client.post(path, json={"ac_id": ac, "reason": "또"}, headers=park), 409, "이미 통과로")
        assert ok(client.get(f"/api/projects/{pid}/agents/A04", headers=park))["ready"] is False
        err(client.post(confirm, headers=park), 409, "아직 통과하지 않은")
    assert ok(client.post(path, json={"ac_id": failed[-1], "reason": "화면에서 확인"}, headers=park)) == {"ready": True}
    assert ok(client.get(f"/api/projects/{pid}/run", headers=park))["status"] == "failed"
    assert ok(client.get(f"/api/projects/{pid}/agents/A04", headers=park))["ready"] is True

    err(client.post(confirm, headers=kim), 403)  # 개발 담당만 확정한다
    ok(client.post(confirm, headers=park))
    err(client.post(confirm, headers=park), 409, "멈춘 실행에서만")
    assert ok(client.get(f"/api/projects/{pid}/agents/A04", headers=park))["ready"] is False

    st = ok(client.get(f"/api/projects/{pid}/run", headers=park))
    assert st["status"] == "waiting_approval" and st["ask"]["kind"] == "G4" and st["failure"] is None
    last = ok(client.get(f"/api/projects/{pid}/agents/A04", headers=park))["rounds"][-1]
    assert all(last["results"][ac] == "fail" for ac in failed)  # 검사 결과는 그대로
    assert last["confirmed"][failed[0]] == {"by": "박개발", "reason": "화면에서 확인"}
    with get_connection() as conn:
        detail = fetch_one(conn, "select detail from approval_requests where run_id = ? and gate = 'G4'", (rid,))["detail"]
    assert sorted(r["ac_id"] for r in detail["results"] if r.get("confirmed")) == sorted(failed)
    err(client.post(path, json={"ac_id": failed[0], "reason": "또"}, headers=park), 409, "멈춘 실행에서만")


def test_redevelop_skips_criteria_confirmed_by_hand(client, monkeypatch):
    """일부를 직접 확인해 통과로 바꾸고 다시 개발하면, A03에는 남은 실패만 고칠 것으로 넘긴다."""

    def all_fail(ctx, phase, sha, url=None):
        return {"sha": sha, "results": [{"ac_id": c["id"], "result": "fail"} for c in ctx["criteria"]], "summary": "실패"}

    monkeypatch.setitem(AGENTS, "test", all_fail)
    seen = []

    def develop(ctx):
        seen.append(ctx.get("feedback") or [])
        return stubs.develop(ctx)

    monkeypatch.setitem(AGENTS, "develop", develop)
    kim, park = login(client, "kim"), login(client, "park")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "park", "roles": ["developer"]}, headers=kim), 201)
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "메모장"}, headers=kim), 202)
    q = next(q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open")
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "나", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    with get_connection() as conn:
        update(conn, "projects", pid, has_ui=0)
    rid = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]

    last = ok(client.get(f"/api/projects/{pid}/agents/A04", headers=park))["rounds"][-1]
    failed = sorted(ac for ac, r in last["results"].items() if r == "fail")
    assert len(failed) >= 2
    ok(client.post(f"/api/projects/{pid}/agents/A04/override", json={"ac_id": failed[0], "reason": "화면에서 확인"}, headers=park))
    ok(client.post(f"/api/runs/{rid}/retry", headers=park))

    feedback = seen[-1]
    assert not any(f.startswith(f"{failed[0]} ") for f in feedback)  # 사람이 통과로 본 조건은 넘기지 않는다
    assert all(any(f.startswith(f"{ac} 실패") for f in feedback) for ac in failed[1:])


def test_fix_loop_limit_and_retry(client, monkeypatch):
    monkeypatch.setattr(config, "FIX_RETRY_LIMIT", 2)
    monkeypatch.setitem(AGENTS, "test", failing_test)

    kim, park = login(client, "kim"), login(client, "park")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "park", "roles": ["developer"]}, headers=kim), 201)
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "메모장"}, headers=kim), 202)
    q = next(q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open")
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "나", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    with get_connection() as conn:  # 화면 없는 프로젝트로 만들어 A02를 건너뛴다
        update(conn, "projects", pid, has_ui=0)

    rid = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]
    # 검사가 실패하면 멈추고 개발 담당이 고른다. 다시 시도하면 A03부터 다시 개발한다
    st = ok(client.get(f"/api/projects/{pid}/run", headers=park))
    assert st["status"] == "failed" and st["retry"] == {"count": 1, "limit": 2}
    assert st["failure"]["kind"] == "test_failed" and "직접 확인" in st["failure"]["reason"]
    _override_checks(client, pid, rid, kim, park)
    ok(client.post(f"/api/runs/{rid}/retry", headers=park))
    st = ok(client.get(f"/api/projects/{pid}/run", headers=park))
    assert st["status"] == "failed" and st["retry"] == {"count": 2, "limit": 2}
    assert st["failure"]["step"] == "A04" and st["failure"]["can_retry"] is True and st["failure"]["kind"] == "fix_limit"
    assert len(ok(client.get(f"/api/projects/{pid}/agents/A04", headers=park))["rounds"]) == 2  # A03이 새 커밋을 만들었다
    _override_checks(client, pid, rid, kim, park)
    assert [s["status"] for s in st["steps"]][1] == "skipped"

    err(client.post(f"/api/runs/{rid}/retry", headers=kim), 403, "개발 담당만")
    monkeypatch.setitem(AGENTS, "test", stubs.test)  # 고쳐졌다
    ok(client.post(f"/api/runs/{rid}/retry", headers=park))
    st = ok(client.get(f"/api/projects/{pid}/run", headers=park))
    assert st["status"] == "waiting_approval" and st["waiting"]["gate"] == "G4"


def test_retry_after_agent_error_resumes_same_step(client, monkeypatch):
    """A04가 검사 실패가 아니라 오류로 멈췄으면, 다시 시도는 A03이 아니라 A04부터 한다."""
    def broken_test(ctx, phase, sha, url=None):
        raise Exception("테스트 에이전트 오류")

    developed = []
    monkeypatch.setitem(AGENTS, "test", broken_test)
    monkeypatch.setitem(AGENTS, "develop", lambda ctx: developed.append(1) or stubs.develop(ctx))

    kim, park = login(client, "kim"), login(client, "park")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "park", "roles": ["developer"]}, headers=kim), 201)
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "메모장"}, headers=kim), 202)
    q = next(q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open")
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "나", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    with get_connection() as conn:
        update(conn, "projects", pid, has_ui=0)

    rid = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]
    st = ok(client.get(f"/api/projects/{pid}/run", headers=park))
    assert st["status"] == "failed" and st["failure"]["step"] == "A04" and "오류" in st["failure"]["reason"]
    assert len(developed) == 1

    monkeypatch.setitem(AGENTS, "test", stubs.test)  # 고쳐졌다
    ok(client.post(f"/api/runs/{rid}/retry", headers=park))
    st = ok(client.get(f"/api/projects/{pid}/run", headers=park))
    assert st["status"] == "waiting_approval" and st["waiting"]["gate"] == "G4"
    assert len(developed) == 1  # A03을 다시 돌리지 않았다


# ── 겹친 요청 (승인 두 번, 버튼 연타) ─────────────────────────


def _failed_run(client, monkeypatch) -> tuple[int, int, dict, dict]:
    """기획 확정까지 하고, A04가 늘 실패해 멈춘 실행을 만든다. (pid, run_id, kim, park)"""
    monkeypatch.setattr(config, "FIX_RETRY_LIMIT", 1)
    monkeypatch.setitem(AGENTS, "test", failing_test)
    kim, park = login(client, "kim"), login(client, "park")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "park", "roles": ["developer"]}, headers=kim), 201)
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "메모장"}, headers=kim), 202)
    q = next(q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open")
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "나", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    with get_connection() as conn:
        update(conn, "projects", pid, has_ui=0)
    rid = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]
    assert ok(client.get(f"/api/projects/{pid}/run", headers=park))["status"] == "failed"
    return pid, rid, kim, park


def _user_id(login_id: str) -> int:
    with get_connection() as conn:
        return fetch_one(conn, "select id from users where login_id = ?", (login_id,))["id"]


def test_retry_and_decide_only_once_with_stale_read(client, monkeypatch):
    """두 요청이 같은 상태를 읽고 동시에 바꾸려 해도 한 번만 반영된다."""
    pid, rid, kim, park = _failed_run(client, monkeypatch)

    # 다시 시도: 두 요청 모두 'failed'를 읽은 상태 (라우터를 거치지 않으니 에이전트는 돌지 않는다)
    with get_connection() as conn:
        stale = controller.get_run(conn, rid)
    with get_connection() as conn:
        controller.retry(conn, dict(stale), _user_id("park"))
    with pytest.raises(HTTPException) as e, get_connection() as conn:
        controller.retry(conn, dict(stale), _user_id("park"))
    assert e.value.status_code == 409

    # 승인: 검사가 고쳐져 G4까지 간 뒤, 두 요청 모두 'pending'을 읽은 상태
    monkeypatch.setitem(AGENTS, "test", stubs.test)
    controller.advance(rid)
    with get_connection() as conn:
        req = fetch_one(conn, "select * from approval_requests where run_id = ? and gate = 'G4' and status = 'pending'", (rid,))
        stale_req = dict(req)
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "choi", "roles": ["deployer"]}, headers=kim), 201)
    with get_connection() as conn:
        approvals.decide(conn, dict(stale_req), _user_id("choi"), "approve", stale_req["target_hash"], None)
    with pytest.raises(HTTPException) as e, get_connection() as conn:
        approvals.decide(conn, dict(stale_req), _user_id("choi"), "approve", stale_req["target_hash"], None)
    assert e.value.status_code == 409
    with get_connection() as conn:
        assert fetch_one(conn, "select count(*) as n from approvals where request_id = ?", (stale_req["id"],))["n"] == 1


def test_change_request_closed_when_a01_fails(client, monkeypatch):
    """확정 뒤 변경 요청 분석(A01)이 실패하면 변경 요청을 닫아, 다시 등록할 수 있게 한다."""
    pid, rid, kim, park = _failed_run(client, monkeypatch)

    def broken(inp):
        raise RuntimeError("LLM 응답 없음")

    monkeypatch.setitem(AGENTS, "plan", broken)
    cid = ok(client.post(f"/api/projects/{pid}/change-requests", json={"text": "제목 길이를 50자로"}, headers=kim), 201)["id"]
    assert ok(client.get(f"/api/change-requests/{cid}", headers=kim))["status"] == "rejected"
    last = ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["messages"][-1]
    assert "다시 등록" in last["body"]

    monkeypatch.setitem(AGENTS, "plan", stubs.plan)  # 고쳐졌다 → 다시 등록하면 분석된다
    cid2 = ok(client.post(f"/api/projects/{pid}/change-requests", json={"text": "제목 길이를 50자로"}, headers=kim), 201)["id"]
    assert ok(client.get(f"/api/change-requests/{cid2}", headers=kim))["status"] == "awaiting_approval"


# ── 배포 대상과 A05 결과 확인 ─────────────────────────────


def _to_g4(client, monkeypatch, expect_g4: bool = True) -> tuple[int, int, dict, dict]:
    """화면 없는 프로젝트를 G4 승인 대기까지 진행한다. (pid, run_id, kim, choi)
    expect_g4=False면 실행을 시작만 하고 G4에 닿았는지는 보지 않는다."""
    monkeypatch.setattr(config, "DEPLOY_REPOSITORY", "team/demo")
    monkeypatch.setattr(config, "ALLOWED_REPOSITORIES", ["team/demo"])
    kim, choi = login(client, "kim"), login(client, "choi")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "choi", "roles": ["deployer"]}, headers=kim), 201)
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "메모장"}, headers=kim), 202)
    q = next(q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open")
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "나", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    with get_connection() as conn:
        update(conn, "projects", pid, has_ui=0)
    rid = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]
    if expect_g4:
        assert ok(client.get(f"/api/projects/{pid}/run", headers=kim))["waiting"]["gate"] == "G4"
    return pid, rid, kim, choi


def _approve_g4(client, rid: int, who: dict) -> dict:
    with get_connection() as conn:
        req = fetch_one(conn, "select * from approval_requests where run_id = ? and gate = 'G4' and status = 'pending'", (rid,))
    detail = ok(client.get(f"/api/approvals/{req['id']}", headers=who))
    ok(client.post(f"/api/approvals/{req['id']}/approve", json={"target_hash": req["target_hash"]}, headers=who))
    return detail


def test_g4_shows_real_target_and_a05_is_checked(client, monkeypatch):
    pid, rid, kim, choi = _to_g4(client, monkeypatch)

    # G4에 실제 배포 대상(설정의 저장소, 프로젝트별 브랜치, 주소)이 보인다
    seen = {}

    def bad_url(ctx, sha):
        seen.update(ctx)
        return {"pushed_sha": sha, "deployment_id": "d1", "deployment_url": "http://evil:1", "summary": "배포"}

    monkeypatch.setitem(AGENTS, "deploy", bad_url)
    detail = _approve_g4(client, rid, choi)
    target = {"repository": "team/demo", "branch": f"release/p{pid}", "environment": "test", "url": f"http://localhost:{9000 + pid}"}
    assert detail["g4"]["target"] == target and detail["deploy_target"] == target
    assert seen["target"] == target and seen["redeploy"] is False

    # 승인한 주소와 다른 곳에 배포했다고 하면 실패
    st = ok(client.get(f"/api/projects/{pid}/run", headers=kim))
    assert st["status"] == "failed" and "배포 주소" in st["failure"]["reason"]


def test_a05_needs_push_record_when_real_deployer_is_used(client, monkeypatch):
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    monkeypatch.setattr(config, "A05_AGENT", "deployer")  # 실제 배포 모드: git_push 기록을 확인한다
    _approve_g4(client, rid, choi)                         # 테스트의 A05는 임시라 push하지 않는다
    st = ok(client.get(f"/api/projects/{pid}/run", headers=kim))
    assert st["status"] == "failed" and "git_push" in st["failure"]["reason"]


def test_stub_a05_skips_push_record_check(client, monkeypatch):
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    monkeypatch.setattr(config, "A05_AGENT", "stub")
    monkeypatch.setattr(config, "USE_WORKSPACE", True)  # workspace 설정과 상관없이 임시 A05는 검사하지 않는다
    _approve_g4(client, rid, choi)
    assert ok(client.get(f"/api/projects/{pid}/run", headers=kim))["status"] == "done"


def test_g4_cannot_be_approved_without_valid_repository(client, monkeypatch):
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    monkeypatch.setattr(config, "A05_AGENT", "deployer")  # 실제 배포 모드에서만 push를 하므로 검사한다
    # 저장소 설정이 빈 서버에서 만든 G4 요청
    with get_connection() as conn:
        conn.execute(
            "update approval_requests set deploy_target = json_set(deploy_target, '$.repository', '') "
            "where run_id = ? and gate = 'G4'", (rid,),
        )
        req = fetch_one(conn, "select * from approval_requests where run_id = ? and gate = 'G4' and status = 'pending'", (rid,))

    detail = ok(client.get(f"/api/approvals/{req['id']}", headers=choi))
    assert "저장소" in detail["g4"]["target_problem"]   # 화면이 승인 버튼을 막고 이유를 보여 준다

    r = client.post(f"/api/approvals/{req['id']}/approve", json={"target_hash": req["target_hash"]}, headers=choi)
    assert r.status_code == 409 and "배포 대상" in r.json()["detail"]
    # 승인 요청은 그대로 대기 중이다 (설정을 고친 뒤 반려하고 다시 진행할 수 있다)
    with get_connection() as conn:
        assert fetch_one(conn, "select status from approval_requests where id = ?", (req["id"],))["status"] == "pending"


def test_redeploy_tells_a05_to_skip_push(client, monkeypatch):
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    _approve_g4(client, rid, choi)
    assert ok(client.get(f"/api/projects/{pid}/run", headers=kim))["status"] == "done"

    seen = {}

    def deploy(ctx, sha):
        """push 없이 deploy_local만 부른 A05 (workspace 서버가 남기는 기록을 흉내 낸다)."""
        seen.update(ctx)
        record(ctx["run_id"], "A05", "deploy_local", sha, True)
        return stubs.deploy(ctx, sha)

    monkeypatch.setitem(AGENTS, "deploy", deploy)
    monkeypatch.setattr(config, "A05_AGENT", "deployer")  # 재배포는 push 기록이 없어도 된다 (deploy_local 기록은 필요)
    new_rid = ok(client.post(f"/api/runs/{rid}/redeploy", headers=choi), 201)["run_id"]
    _approve_g4(client, new_rid, choi)
    assert seen["redeploy"] is True
    st = ok(client.get(f"/api/projects/{pid}/run", headers=kim))
    assert st["status"] == "done", st.get("failure")


def test_rejecting_redeploy_cancels_it(client, monkeypatch):
    """재배포를 G4에서 반려하면 A03으로 돌아가지 않고 재배포만 취소된다 (원래 실행은 done 그대로)."""
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    _approve_g4(client, rid, choi)
    new_rid = ok(client.post(f"/api/runs/{rid}/redeploy", headers=choi), 201)["run_id"]
    with get_connection() as conn:
        req = fetch_one(conn, "select * from approval_requests where run_id = ? and gate = 'G4' and status = 'pending'", (new_rid,))
    ok(client.post(f"/api/approvals/{req['id']}/reject", json={"target_hash": req["target_hash"], "comment": "지금은 안 됩니다."}, headers=choi))
    with get_connection() as conn:
        new = fetch_one(conn, "select * from runs where id = ?", (new_rid,))
        old = fetch_one(conn, "select * from runs where id = ?", (rid,))
        plan = fetch_one(conn, "select status from run_plans where id = ?", (new["plan_id"],))
    assert new["status"] == "void" and new["current_step"] is None
    assert old["status"] == "done" and plan["status"] != "void"
    # 취소된 재배포는 다음 재배포를 막지 않는다
    ok(client.post(f"/api/runs/{rid}/redeploy", headers=choi), 201)


def test_error_while_saving_result_fails_the_run(client, monkeypatch):
    """에이전트 결과를 반영하다 예외가 나면 running으로 남지 않고 실패가 된다 (sweep이 유료 호출을 되풀이하지 않게)."""
    calls = []

    def bad_develop(*args, **kwargs):
        calls.append(1)
        return {"summary": "모양이 다른 결과"}  # tech_spec, candidate_sha가 없다

    monkeypatch.setitem(AGENTS, "develop", bad_develop)
    pid, rid, kim, choi = _to_g4(client, monkeypatch, expect_g4=False)
    st = ok(client.get(f"/api/projects/{pid}/run", headers=kim))
    assert st["status"] == "failed" and st["failure"]["step"] == "A03"
    assert len(calls) == 1
    controller.advance(rid)  # sweep이 다시 불러도 실패한 실행은 움직이지 않는다
    assert len(calls) == 1


# ── txt 파일로 메시지 보내기 ──────────────────────────────


def test_message_file_upload(client):
    kim, out = login(client, "kim"), login(client, "out")
    pid = ok(client.post("/api/projects", json={"name": "장비 대여"}, headers=kim), 201)["id"]
    url = f"/api/projects/{pid}/messages/file"

    def send(name, data: bytes, headers=kim, **form):
        return client.post(url, files={"file": (name, data, "text/plain")}, data=form, headers=headers)

    # 권한 먼저, 그다음 파일 검사 (로그인 쿠키를 지워야 '로그인 안 함'이 된다)
    client.cookies.clear()
    err(send("a.txt", b"x", headers={}), 401)
    err(send("a.txt", b"x", headers=out), 403)
    err(send("a.md", b"x"), 400, "txt 파일만")
    err(send("a.txt", b"x" * 500_001), 413, "500KB")
    err(send("a.txt", b"   \r\n "), 400, "내용을 입력")
    err(send("a.txt", b"x", kind="answer"), 400, "입력창으로")

    # UTF-8(BOM 포함)과 cp949(메모장) 모두 읽고, 입력창의 말을 앞에 붙인다. 줄바꿈은 \n으로
    ok(send("a.txt", "﻿사내 장비 대여\r\n웹 서비스".encode("utf-8"), note="참고해 줘"), 202)
    ok(send("b.txt", "모니터 반납 알림".encode("cp949")), 202)
    bodies = [m["body"] for m in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["messages"] if m["sender"] == "user"]
    assert bodies == ["참고해 줘\n\n사내 장비 대여\n웹 서비스", "모니터 반납 알림"]


def test_create_project_with_repository(client, monkeypatch):
    """새 프로젝트를 만들 때 팀원 초대와 GitHub 저장소 만들기를 한 번에 한다. 실패하면 프로젝트도 남지 않는다."""
    from integrations import github
    from integrations.mcp_client import McpError
    from workspace_server import guards

    kim = login(client, "kim")
    made = []

    def fake_create(name, description=""):
        if name == "taken":
            raise McpError("GitHub에 이미 'taken' 저장소가 있습니다.")
        made.append(name)
        return f"Songjeongkeun/{name}"

    monkeypatch.setattr(config, "CREATE_REPOSITORY", True)
    monkeypatch.setattr(github, "create_repository", fake_create)
    assert ok(client.get("/api/me", headers=kim))["create_repository"] is True
    count = lambda: len(ok(client.get("/api/projects", headers=kim))["projects"])

    # 저장소 이름이 없거나 규칙에 맞지 않으면 GitHub에 묻기 전에 막는다
    err(client.post("/api/projects", json={"name": "a"}, headers=kim), 400, "저장소 이름을 입력")
    err(client.post("/api/projects", json={"name": "a", "repository": "회의실"}, headers=kim), 400, "영문, 숫자")
    # 초대가 실패하면 저장소를 만들지 않는다
    err(client.post("/api/projects", json={"name": "a", "repository": "room", "members": [{"login_id": "nobody"}]}, headers=kim), 404)
    # GitHub에서 실패하면 프로젝트와 초대도 되돌린다
    err(client.post("/api/projects", json={"name": "a", "repository": "taken", "members": [{"login_id": "lee", "roles": ["designer"]}]}, headers=kim), 502, "프로젝트도 만들지 않았습니다")
    assert made == [] and count() == 0

    body = {"name": "회의실 예약", "repository": "room-booking", "members": [{"login_id": "lee", "roles": ["designer"]}]}
    out = ok(client.post("/api/projects", json=body, headers=kim), 201)
    assert out["repository"] == "Songjeongkeun/room-booking" and made == ["room-booking"]
    pid = out["id"]
    assert ok(client.get(f"/api/projects/{pid}", headers=kim))["repository"] == "Songjeongkeun/room-booking"
    # 만들 때 작업 폴더가 저장소 이름으로 생기고, 에이전트가 쓰는 폴더도 같은 곳이다
    folder = config.WORKSPACE_ROOT / "room-booking"
    assert (folder / ".git").is_dir() and guards.workspace_dir(pid) == folder.resolve()

    # 배포 대상은 그 프로젝트의 저장소이고, push 검사는 그 저장소만 허용한다
    with get_connection() as conn:
        project = fetch_one(conn, "select * from projects where id = ?", (pid,))
        target = controller.default_target(project)
        assert target["repository"] == "Songjeongkeun/room-booking"
        guards.check_deploy_target(target, guards.project_repository(conn, pid))
        with pytest.raises(guards.Denied):
            guards.check_deploy_target({**target, "repository": "Songjeongkeun/other"}, guards.project_repository(conn, pid))


def test_create_project_without_repository_setting(client):
    """설정이 꺼져 있으면 저장소 칸 없이 예전처럼 만든다 (공용 테스트 저장소를 쓴다)."""
    kim = login(client, "kim")
    assert ok(client.get("/api/me", headers=kim))["create_repository"] is False
    out = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)
    assert out["repository"] is None


def test_github_collaborator_invites(client, monkeypatch):
    """GitHub 아이디가 있는 멤버를 저장소 협력자로 초대하고 Slack에 알린다. 초대 실패로 프로젝트를 되돌리지 않는다."""
    from integrations import github
    from integrations.mcp_client import McpError

    kim, lee = login(client, "kim"), login(client, "lee")
    sent = []

    def fake_add(repository, github_login):
        if github_login == "typo-user":
            raise McpError(f"{github_login} 초대 실패: 404 없는 GitHub 아이디")
        sent.append((repository, github_login))
        return {"status": "invited", "url": f"https://github.com/{repository}/invitations"}

    monkeypatch.setattr(config, "CREATE_REPOSITORY", True)
    monkeypatch.setattr(github, "create_repository", lambda name, description="": f"Songjeongkeun/{name}")
    monkeypatch.setattr(github, "add_collaborator", fake_add)
    with get_connection() as conn:
        update(conn, "users", fetch_one(conn, "select id from users where login_id = 'kim'")["id"], github_login="kim-gh", slack_user_id="UKIM")
        update(conn, "users", fetch_one(conn, "select id from users where login_id = 'lee'")["id"], github_login="typo-user", slack_user_id="ULEE")

    body = {"name": "회의실", "repository": "room", "members": [{"login_id": "lee", "roles": ["designer"]}, {"login_id": "park", "roles": ["developer"]}]}
    out = ok(client.post("/api/projects", json=body, headers=kim), 201)
    pid = out["id"]
    # kim은 초대되고, lee는 아이디가 틀려 실패 목록에, park은 GitHub 아이디가 없어 건너뜀. 프로젝트는 그대로
    assert sent == [("Songjeongkeun/room", "kim-gh")]
    assert len(out["github_failures"]) == 1 and "이디자인" in out["github_failures"][0]
    # Slack: 만든 사람(kim)에게 "만들었습니다" + GitHub 수락 링크, 같이 초대한 lee에게 "초대됐습니다" (GitHub은 실패라 링크 없음)
    # park은 Slack ID가 없어 쌓이지 않는다. 생성 때는 GitHub 안내를 따로 보내지 않는다
    with get_connection() as conn:
        rows = {r["recipient"]: r for r in conn.execute("select recipient, event, payload from notifications where channel = 'slack'")}
    assert set(rows) == {"UKIM", "ULEE"}
    assert rows["UKIM"]["event"] == "project_created" and "invitations" in rows["UKIM"]["payload"] and "기획" in rows["UKIM"]["payload"]
    assert rows["ULEE"]["event"] == "member_joined" and "디자인" in rows["ULEE"]["payload"] and "invitations" not in rows["ULEE"]["payload"]

    # 멤버 화면에서는 Slack·GitHub 아이디를 바꿀 수 없다 (계정에 하나라 다른 프로젝트 알림까지 바뀌므로)
    members_view = ok(client.get(f"/api/projects/{pid}/members", headers=kim))
    lee_id = next(m["user_id"] for m in members_view["members"] if m["login_id"] == "lee")
    assert members_view["repository"] == "Songjeongkeun/room"
    ok(client.patch(f"/api/projects/{pid}/members/{lee_id}", json={"github_login": "kim-gh", "slack_user_id": "UKIM"}, headers=kim))
    with get_connection() as conn:
        lee = fetch_one(conn, "select slack_user_id, github_login from users where id = ?", (lee_id,))
    assert (lee["slack_user_id"], lee["github_login"]) == ("ULEE", "typo-user") and len(sent) == 1

    # 나중에 초대하는 멤버도 계정에 등록된 GitHub 아이디로 협력자 초대된다. 요청에 넣은 값은 쓰지 않는다
    with get_connection() as conn:
        update(conn, "users", fetch_one(conn, "select id from users where login_id = 'choi'")["id"], github_login="choi-gh", slack_user_id="UCHOI")
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "choi", "roles": ["deployer"], "github_login": "kim-gh", "slack_user_id": "UKIM"}, headers=kim), 201)
    assert sent[-1] == ("Songjeongkeun/room", "choi-gh")
    with get_connection() as conn:  # 초대 알림 하나에 역할과 GitHub 수락 링크가 같이 들어간다
        rows = conn.execute("select event, payload from notifications where recipient = 'UCHOI'").fetchall()
        choi = fetch_one(conn, "select slack_user_id, github_login from users where login_id = 'choi'")
    assert [r["event"] for r in rows] == ["member_joined"] and "배포" in rows[0]["payload"] and "invitations" in rows[0]["payload"]
    assert (choi["slack_user_id"], choi["github_login"]) == ("UCHOI", "choi-gh")


# ── G3 계획 밖 파일 ───────────────────────────────────────


def test_g3_lists_files_a03_refused_to_write(client, monkeypatch):
    """workspace 서버를 안 쓰면 G3에는 A03이 계획 밖이라 쓰지 않은 파일이 올라오고, 화면이 그렇게 알 수 있다(kind=refused)."""
    refused = [{"path": "app/new.py", "reason": "작업 계획 밖이라 쓰지 않습니다."}]
    monkeypatch.setitem(AGENTS, "develop", lambda ctx: {**stubs.develop(ctx), "out_of_plan": refused})
    pid, rid, kim, choi = _to_g4(client, monkeypatch, expect_g4=False)
    st = ok(client.get(f"/api/projects/{pid}/run", headers=kim))
    assert st["waiting"]["gate"] == "G3"
    detail = ok(client.get(f"/api/approvals/{st['waiting']['approval_id']}", headers=kim))
    assert detail["g3"]["kind"] == "refused" and detail["g3"]["changes"] == refused and detail["summary"] == "계획 밖 파일 1개"
    assert ok(client.get(f"/api/projects/{pid}/agents/A03", headers=kim))["out_of_plan_kind"] == "refused"


def test_g3_ignores_files_orbit_writes(client, monkeypatch):
    """git으로 비교할 때(workspace 서버), A03 어댑터가 직접 쓰는 docker-compose.yml과 API 명세서 PDF는 계획 밖 변경이 아니다."""
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    monkeypatch.setattr(config, "USE_WORKSPACE", True)
    changed = ["docker-compose.yml", "docs/API_명세서.pdf", "backend/app.py"]
    monkeypatch.setattr(controller.gitops, "changed_paths", lambda *a, **k: list(changed))
    with get_connection() as conn:
        run = {**controller.get_run(conn, rid), "current_step": "G3", "status": "running"}
        controller._open_gate(conn, run, "G3")  # 계획 안(backend/)과 Orbit 파일뿐 → 승인 없이 넘어간다
        assert controller.get_run(conn, rid)["current_step"] == "A04" and not approvals.pending(conn, pid, "G3", rid)
        changed.append("secret.py")
        controller._open_gate(conn, run, "G3")
        req = approvals.pending(conn, pid, "G3", rid)[0]
        assert req["detail"]["kind"] == "changed" and [c["path"] for c in req["detail"]["changes"]] == ["secret.py"]
        conn.rollback()


# ── A06 QA ────────────────────────────────────────────────


def _qa_with_defects(ctx, sha):
    return {
        "sha": sha, "url": "http://localhost:9501", "defect_count": 2,
        "defects": [
            {"id": "EXP-02-01", "name": "필수 입력 검증", "phase": "1차 탐색", "note": "빈 값이 저장된다",
             "body": "- 입력과 행동: 제목을 비우고 저장\n- 기대 결과: 필수 입력 안내\n- 실제 결과: 빈 값이 저장된다",
             "issue_url": "https://github.com/team/demo/issues/1"},
            {"id": "REQ-01-03", "name": "중복 예약", "phase": "2차 요구사항", "note": "같은 시간대가 두 번 예약된다", "issue_url": None},
        ],
        "issue_urls": ["https://github.com/team/demo/issues/1"], "security_status": "not_run",
        "counts": {"1차 탐색": {"PASS": 10, "FAIL": 1}}, "report_path": None, "summary": "QA 결함 2건, 이슈 1건 등록 (1건은 등록하지 못함)",
    }


def _to_qa_review(client, monkeypatch) -> tuple[int, int, dict, dict, dict, str]:
    """QA 결함 2건이 나와 개발 담당의 확인을 기다리는 데까지 진행한다. (pid, run_id, kim, choi, park, 검사한 커밋)"""
    monkeypatch.setitem(AGENTS, "qa", _qa_with_defects)
    pid, rid, kim, choi = _to_g4(client, monkeypatch, expect_g4=False)
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "park", "roles": ["developer"]}, headers=kim), 201)
    with get_connection() as conn:
        sha = controller.get_run(conn, rid)["tested_sha"]
    return pid, rid, kim, choi, login(client, "park"), sha


def test_qa_defects_wait_for_developer(client, monkeypatch):
    """결함이 나오면 G4로 가지 않고 개발 담당의 확인을 기다린다. 실행 상태와 QA 화면에 결함과 이슈가 보인다."""
    pid, rid, kim, choi, park, sha = _to_qa_review(client, monkeypatch)
    st = ok(client.get(f"/api/projects/{pid}/run", headers=park))
    assert st["status"] == "waiting_input" and st["current_step"] == "A06" and st["waiting"] is None
    assert st["input"] == {"type": "qa_review", "role": "developer", "sha": sha, "defect_count": 2, "can_confirm": True}
    assert st["ask"]["kind"] == "qa_review" and st["ask"]["agent"] == "A06" and st["ask"]["can_decide"] is True
    assert ok(client.get(f"/api/projects/{pid}/run", headers=choi))["ask"]["can_decide"] is False
    qa_step = next(s for s in st["steps"] if s["agent"] == "A06")
    assert qa_step["label"] == "QA" and qa_step["status"] == "waiting" and "결함 2건" in qa_step["summary"]
    assert [l["url"] for l in qa_step["links"]] == ["https://github.com/team/demo/issues/1"]
    qa_view = ok(client.get(f"/api/projects/{pid}/agents/A06", headers=kim))
    assert [d["id"] for d in qa_view["qa"]["defects"]] == ["EXP-02-01", "REQ-01-03"] and "report_path" not in qa_view["qa"]
    assert qa_view["review"] is None
    err(client.get(f"/api/projects/{pid}/runs/{rid}/qa/report", headers=kim), 404, "QA 보고서")
    with get_connection() as conn:  # 개발 담당에게 Slack으로 확인을 요청한다
        conn.execute("update users set slack_user_id = 'UPARK' where login_id = 'park'")
        notify.qa_review(conn, controller.get_run(conn, rid), 2)
        sent = fetch_one(conn, "select * from notifications where run_id = ? and event = 'qa_review'", (rid,))
    assert sent["recipient"] == "UPARK" and "QA에서 결함 2건" in sent["payload"]["text"] and f"/projects/{pid}/agents/A06" in sent["payload"]["text"]

    # 개발 담당만, 지금 QA 결과의 결함만 고를 수 있다
    review = f"/api/projects/{pid}/agents/A06/review"
    err(client.post(review, json={"sha": sha, "picks": []}, headers=choi), 403)
    err(client.post(review, json={"sha": "0" * 40, "picks": []}, headers=park), 409, "QA 결과가 바뀌었습니다")
    err(client.post(review, json={"sha": sha, "picks": [{"index": 2}]}, headers=park), 400, "결함이 QA 결과에 없습니다")
    err(client.post(review, json={"sha": sha, "picks": [{"index": 0}, {"index": 0}]}, headers=park), 400)
    err(client.post(review, json={"sha": sha, "picks": [{"index": 0, "comment": "가" * 1001}]}, headers=park), 400, "1,000자")

    # 하나도 고르지 않으면 고치지 않고 배포 승인으로 넘어간다. G4에 개발 담당이 확인했다고 보인다
    assert ok(client.post(review, json={"sha": sha, "picks": []}, headers=park), 202)["next"] == "G4"
    err(client.post(review, json={"sha": sha, "picks": []}, headers=park), 409, "기다리는 실행이 아닙니다")
    assert ok(client.get(f"/api/projects/{pid}/run", headers=kim))["waiting"]["gate"] == "G4"
    assert ok(client.get(f"/api/projects/{pid}/agents/A06", headers=kim))["review"]["picks"] == []
    detail = _approve_g4(client, rid, choi)
    assert detail["g4"]["qa"]["defect_count"] == 2 and detail["g4"]["qa"]["issue_urls"] == ["https://github.com/team/demo/issues/1"]
    assert detail["g4"]["qa"]["review"]["by"] == "박개발"
    deploy_view = ok(client.get(f"/api/projects/{pid}/agents/A05", headers=kim))
    assert deploy_view["qa"]["defect_count"] == 2
    assert deploy_view["qa_review"]["by"] == "박개발" and deploy_view["qa_review"]["picks"] == []
    assert ok(client.get(f"/api/projects/{pid}/run", headers=kim))["status"] == "done"

    # 재배포도 같은 커밋이므로 '고치지 않기로 함'이 G4와 배포 화면에 그대로 보인다
    re = ok(client.post(f"/api/runs/{rid}/redeploy", headers=choi), 201)
    assert ok(client.get(f"/api/approvals/{re['approval_id']}", headers=choi))["g4"]["qa"]["review"]["by"] == "박개발"
    assert ok(client.get(f"/api/projects/{pid}/agents/A05", headers=kim))["qa_review"]["by"] == "박개발"


def test_picked_qa_defects_go_to_a03_with_comments(client, monkeypatch):
    """고른 결함만 이슈 본문과 개발 담당 의견을 붙여 A03에 넘어가고, 고친 코드는 A04 → A06을 다시 거쳐 다시 확인을 기다린다.
    A03이 고친 뒤에는 같은 결함을 다시 넘기지 않는다."""
    pid, rid, kim, choi, park, sha = _to_qa_review(client, monkeypatch)
    got = []
    monkeypatch.setitem(AGENTS, "develop", lambda ctx: (got.append(list(ctx["feedback"])), stubs.develop(ctx))[1])
    picks = [{"index": 1, "comment": "  같은 회의실 같은 시간이면 막아 주세요.  "}]
    assert ok(client.post(f"/api/projects/{pid}/agents/A06/review", json={"sha": sha, "picks": picks}, headers=park), 202)["next"] == "A03"
    assert got == [["QA 결함 REQ-01-03 중복 예약: 같은 시간대가 두 번 예약된다\n  개발 담당 의견: 같은 회의실 같은 시간이면 막아 주세요."]]

    view = ok(client.get(f"/api/projects/{pid}/agents/A06", headers=kim))
    st = ok(client.get(f"/api/projects/{pid}/run", headers=kim))
    assert st["status"] == "waiting_input" and st["input"]["type"] == "qa_review"  # 고친 코드의 QA에서 또 결함이 나왔다
    assert view["review"] is None  # 새 커밋의 QA는 아직 정하지 않았다
    assert any("QA 결함 1건을 개발로 보냈습니다.\n- REQ-01-03 중복 예약: 같은 회의실" in m["body"] for m in view["messages"])

    # 정한 뒤 A03이 한 번 고쳤으면, 같은 커밋의 QA를 다시 정하기 전에는 그 결함을 또 넘기지 않는다 (예: G3 반려로 다시 A03)
    with get_connection() as conn:
        run = {**controller.get_run(conn, rid), "current_step": "A03"}
        new_sha = run["tested_sha"]
        insert(conn, "qa_reviews", run_id=rid, sha=new_sha, user_id=1, picks=[{"index": 0, "id": "EXP-02-01", "name": "x", "comment": ""}])
        assert controller._feedback(conn, run)[0].startswith("QA 결함 EXP-02-01")
        controller._add_step(conn, run, "A03", "completed", "수정")
        assert not any(f.startswith("QA 결함") for f in controller._feedback(conn, run))


def test_g4_rejection_after_qa_review_sends_only_the_comment(client, monkeypatch):
    """고치지 않기로 하고 넘긴 결함은 G4에서 반려해도 A03에 넘기지 않는다 (반려 의견만).
    확인 단계를 넣기 전의 실행(정한 기록이 없음)은 예전처럼 결함을 모두 넘긴다."""
    pid, rid, kim, choi, park, sha = _to_qa_review(client, monkeypatch)
    ok(client.post(f"/api/projects/{pid}/agents/A06/review", json={"sha": sha, "picks": []}, headers=park), 202)
    got = []
    monkeypatch.setitem(AGENTS, "develop", lambda ctx: (got.append(list(ctx["feedback"])), stubs.develop(ctx))[1])
    with get_connection() as conn:
        req = fetch_one(conn, "select * from approval_requests where run_id = ? and gate = 'G4' and status = 'pending'", (rid,))
        # 예전 실행: 정한 기록이 없으면 G4 반려 때 결함을 모두 넘긴다
        run = {**controller.get_run(conn, rid), "current_step": "A03"}
        conn.execute("delete from qa_reviews where run_id = ?", (rid,))
        assert [f.split(":")[0] for f in controller._feedback(conn, run)] == ["QA 결함 EXP-02-01 필수 입력 검증", "QA 결함 REQ-01-03 중복 예약"]
        conn.rollback()
    ok(client.post(f"/api/approvals/{req['id']}/reject", json={"target_hash": req["target_hash"], "comment": "문구를 고쳐 주세요."}, headers=choi))
    assert got[0] == ["G4 반려: 문구를 고쳐 주세요."]


def test_qa_report_download(client, monkeypatch, tmp_path):
    pdf = tmp_path / "qa.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    monkeypatch.setitem(AGENTS, "qa", lambda ctx, sha: {**stubs.qa(ctx, sha), "report_path": str(pdf)})
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    view = ok(client.get(f"/api/projects/{pid}/agents/A06", headers=kim))["qa"]
    assert view["report_url"] == f"/api/projects/{pid}/runs/{rid}/qa/report"
    r = client.get(view["report_url"], headers=kim)
    assert r.status_code == 200 and r.content == b"%PDF-1.4 test"
    err(client.get(f"/api/projects/{pid + 1}/runs/{rid}/qa/report", headers=kim), 404)


def test_qa_error_stops_and_retry_resumes(client, monkeypatch):
    """QA 도구가 실패하면 멈추고, 개발 담당이 [다시 시도]하면 A06부터 다시 한다."""
    def broken(ctx, sha):
        raise RuntimeError("QA 환경이 응답하지 않았습니다.")

    monkeypatch.setattr(config, "DEPLOY_REPOSITORY", "team/demo")
    monkeypatch.setitem(AGENTS, "qa", broken)
    kim, park = login(client, "kim"), login(client, "park")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "park", "roles": ["developer"]}, headers=kim), 201)
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "메모장"}, headers=kim), 202)
    q = next(q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open")
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "나", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    with get_connection() as conn:
        update(conn, "projects", pid, has_ui=0)
    rid = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]

    st = ok(client.get(f"/api/projects/{pid}/run", headers=park))
    assert st["status"] == "failed" and st["failure"]["step"] == "A06" and st["failure"]["can_retry"] is True
    assert "응답하지 않았습니다" in st["failure"]["reason"]
    monkeypatch.setitem(AGENTS, "qa", stubs.qa)
    ok(client.post(f"/api/runs/{rid}/retry", headers=park))
    assert ok(client.get(f"/api/projects/{pid}/run", headers=park))["waiting"]["gate"] == "G4"


def test_qa_must_check_the_tested_commit(client, monkeypatch):
    monkeypatch.setitem(AGENTS, "qa", lambda ctx, sha: {**stubs.qa(ctx, sha), "sha": "0" * 40})
    monkeypatch.setattr(config, "DEPLOY_REPOSITORY", "team/demo")
    kim = login(client, "kim")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "메모장"}, headers=kim), 202)
    q = next(q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open")
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "나", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    with get_connection() as conn:
        update(conn, "projects", pid, has_ui=0)
    ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))
    st = ok(client.get(f"/api/projects/{pid}/run", headers=kim))
    assert st["status"] == "failed" and st["failure"]["step"] == "A06" and "커밋이" in st["failure"]["reason"]


def test_old_run_steps_table_is_upgraded(tmp_path, monkeypatch):
    """A06을 넣기 전에 만든 DB도 기록을 그대로 두고 A06 기록을 받게 바뀐다."""
    import sqlite3

    import db

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "old.db")
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.executescript(db.SCHEMA.replace(", 'A06'", ""))  # A06이 없던 예전 표 모양
        conn.execute("insert into run_steps (project_id, agent, status, summary, created_at) values (1, 'A04', 'completed', '예전 기록', 'x')")
    init_db()
    init_db()  # 두 번 불러도 괜찮다
    with sqlite3.connect(config.DB_PATH) as conn:  # 프로젝트 1은 만들지 않아서 외래 키 검사 없이 연다
        assert [r[0] for r in conn.execute("select summary from run_steps")] == ["예전 기록"]
        conn.execute("insert into run_steps (project_id, agent, status, created_at) values (1, 'A06', 'completed', 'y')")


def test_old_change_request_steps_get_qa(client):
    """A06을 넣기 전에 분석한 변경 요청(다시 할 단계에 QA 없음)으로 시작해도 테스트 뒤에 QA를 넣는다."""
    kim = login(client, "kim")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    with get_connection() as conn:
        project = fetch_one(conn, "select * from projects where id = ?", (pid,))
        planning = {"id": None, "version": 1, "content_hash": "x"}
        rid = controller.start_run(conn, project, planning, steps=["A03", "A04", "A05"])
        steps = fetch_one(conn, "select p.steps from runs r join run_plans p on p.id = r.plan_id where r.id = ?", (rid,))["steps"]
    assert steps == ["A03", "A04", "A06", "A05"]


def test_member_candidates_fill_slack_and_github(client):
    """초대 창: 사내 아이디나 이름으로 찾으면 Slack, GitHub 아이디가 같이 온다. 이미 멤버인 사람은 빠진다."""
    kim, lee = login(client, "kim"), login(client, "lee")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    with get_connection() as conn:
        choi = fetch_one(conn, "select id from users where login_id = 'choi'")["id"]
        update(conn, "users", choi, slack_user_id="UCHOI", github_login="choi-gh")
    url = f"/api/projects/{pid}/members/candidates"

    found = ok(client.get(url, params={"q": "ch"}, headers=kim))["users"]
    assert [(u["login_id"], u["name"], u["slack_user_id"], u["github_login"]) for u in found] == [("choi", "최배포", "UCHOI", "choi-gh")]
    assert [u["login_id"] for u in ok(client.get(url, params={"q": "디자인"}, headers=kim))["users"]] == ["lee"]  # 이름으로도
    assert ok(client.get(url, params={"q": "%"}, headers=kim))["users"] == []  # %, _ 는 글자 그대로 찾는다
    assert ok(client.get(url, params={"q": "  "}, headers=kim))["users"] == []
    assert "kim" not in [u["login_id"] for u in ok(client.get(url, params={"q": "i"}, headers=kim))["users"]]  # 생성자는 이미 멤버

    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "lee", "roles": ["designer"]}, headers=kim), 201)
    assert ok(client.get(url, params={"q": "lee"}, headers=kim))["users"] == []  # 초대한 사람은 빠진다
    err(client.get(url, params={"q": "ch"}, headers=lee), 403, "만든 사람만")  # 멤버여도 생성자가 아니면 못 찾는다
    err(client.get(url, params={"q": "ch"}, headers=login(client, "out")), 403)


# ── 변경 요청과 진행 중인 실행 ────────────────────────────


def _same_plan(inp):
    """변경 요청 문구를 반영하지 않는 A01: 기획서가 그대로라 다시 할 단계가 없다."""
    return stubs.plan({**inp, "messages": [m for m in inp["messages"] if m["kind"] != "revision"]})


def test_change_request_without_rerun_keeps_run(client, monkeypatch):
    """바뀌는 것이 없는 변경 요청은 진행 중인 실행을 무효로 하지 않는다. 처리 중에는 승인만 막는다."""
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    err(client.post(f"/api/projects/{pid}/change-requests", json={"text": "문구만 다듬어 줘"}, headers=choi), 403, "기획 담당만")

    monkeypatch.setitem(AGENTS, "plan", _same_plan)
    cid = ok(client.post(f"/api/projects/{pid}/change-requests", json={"text": "문구만 다듬어 줘"}, headers=kim), 201)["id"]
    assert ok(client.get(f"/api/change-requests/{cid}", headers=kim))["status"] == "awaiting_approval"
    run = ok(client.get(f"/api/projects/{pid}/run", headers=kim))
    assert run["status"] == "waiting_approval" and run["waiting"]["gate"] == "G4"  # 무효가 되지 않았다

    # 처리 중에는 G4 승인과 재배포를 막는다
    with get_connection() as conn:
        req = fetch_one(conn, "select * from approval_requests where run_id = ? and gate = 'G4' and status = 'pending'", (rid,))
    err(client.post(f"/api/approvals/{req['id']}/approve", json={"target_hash": req["target_hash"]}, headers=choi), 409, "변경 요청")

    # G1을 다시 확정하면 다시 할 단계가 없으니 새 실행 없이 끝나고, 멈춰 있던 승인을 할 수 있다
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    assert ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"] is None
    assert ok(client.get(f"/api/change-requests/{cid}", headers=kim))["status"] == "done"
    _approve_g4(client, rid, choi)
    assert ok(client.get(f"/api/projects/{pid}/run", headers=kim))["status"] == "done"


def test_rejected_change_request_is_not_sent_again(client, monkeypatch):
    """변경 요청 글은 메시지로 남지만 A01에는 변경 요청으로만 넘긴다. 실패해 반려된 변경 요청은 다음 변경 요청 때 다시 넘어가지 않는다."""
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    seen = []

    def failing(inp):
        seen.append(inp)
        raise Exception("반영하지 못함")

    monkeypatch.setitem(AGENTS, "plan", failing)
    first = ok(client.post(f"/api/projects/{pid}/change-requests", json={"text": "로그인 화면을 추가해 주세요"}, headers=kim), 201)["id"]
    assert ok(client.get(f"/api/change-requests/{first}", headers=kim))["status"] == "rejected"

    monkeypatch.setitem(AGENTS, "plan", lambda inp: (seen.append(inp), _same_plan(inp))[1])
    second = ok(client.post(f"/api/projects/{pid}/change-requests", json={"text": "로그인 화면을 만들고 싶어"}, headers=kim), 201)["id"]
    assert ok(client.get(f"/api/change-requests/{second}", headers=kim))["status"] == "awaiting_approval"

    assert [inp["change_request"] for inp in seen] == ["로그인 화면을 추가해 주세요", "로그인 화면을 만들고 싶어"]
    marked = {m["body"]: m["change_request"] for m in seen[1]["messages"] if m["kind"] == "revision"}
    assert marked == {"로그인 화면을 추가해 주세요": True, "로그인 화면을 만들고 싶어": True}


def test_change_request_with_rerun_voids_run_on_confirm(client, monkeypatch):
    """다시 할 단계가 있으면 G1 재확정 때 진행 중이던 실행을 무효로 하고 새 실행을 시작한다."""
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    cid = ok(client.post(f"/api/projects/{pid}/change-requests", json={"text": "예약은 2시간까지"}, headers=kim), 201)["id"]
    with get_connection() as conn:
        assert controller.get_run(conn, rid)["status"] == "waiting_approval"
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    new = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]
    with get_connection() as conn:
        assert controller.get_run(conn, rid)["status"] == "void"
        assert controller.get_run(conn, new)["change_request_id"] == cid


# ── A05 결과 확인 실패 뒤 다시 시도 ───────────────────────


def test_deploy_check_retry_asks_g4_again(client, monkeypatch):
    """승인 기록과 맞지 않아 멈춘 배포는 다시 시도해도 바로 배포하지 않고 G4 승인을 다시 받는다."""
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    monkeypatch.setattr(config, "A05_AGENT", "deployer")
    with get_connection() as conn:
        sha = controller.get_run(conn, rid)["tested_sha"]
    for tool in ("git_push", "deploy_local"):  # 승인 전의 성공 기록 (지난 시도)은 이번 배포의 증거가 아니다
        record(rid, "A05", tool, sha, True)
    _approve_g4(client, rid, choi)
    st = ok(client.get(f"/api/projects/{pid}/run", headers=kim))
    assert st["status"] == "failed" and "git_push" in st["failure"]["reason"]

    calls = []
    monkeypatch.setitem(AGENTS, "deploy", lambda ctx, sha: calls.append(sha) or stubs.deploy(ctx, sha))
    ok(client.post(f"/api/runs/{rid}/retry", headers=choi))
    st = ok(client.get(f"/api/projects/{pid}/run", headers=kim))
    assert st["status"] == "waiting_approval" and st["waiting"]["gate"] == "G4" and calls == []


# ── 프로젝트 작업 공간 잠금 ───────────────────────────────


def test_workspace_lock_is_per_project():
    import threading

    done = threading.Event()

    def other_run():
        with controller._workspace_lock(1, "A04"):
            done.set()

    with controller._workspace_lock(1, "A03"):
        t = threading.Thread(target=other_run)
        t.start()
        assert not done.wait(0.2)  # 같은 프로젝트의 다른 실행은 기다린다
        with controller._workspace_lock(2, "A03"), controller._workspace_lock(1, "A02"):
            pass  # 다른 프로젝트, 작업 공간을 쓰지 않는 단계는 기다리지 않는다
    assert done.wait(2)
    t.join()


def test_voided_run_commit_is_reset(client, monkeypatch):
    """A03이 도는 사이 실행이 무효가 되면, 그 A03이 남긴 커밋을 되돌려 새 실행이 이어받지 않게 한다."""
    from workspace_server import gitops

    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    root = guards.workspace_dir(pid)
    gitops.ensure_repo(root)
    (root / "a.txt").write_text("a")
    gitops.git(root, "add", "-A")
    gitops.git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    base = gitops.git(root, "rev-parse", "HEAD")

    def develop_then_voided(ctx):
        (root / "old.txt").write_text("무효가 된 실행의 코드")
        gitops.git(root, "add", "-A")
        gitops.git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "old")
        with get_connection() as conn:
            controller.void_active_run(conn, pid)
        return stubs.develop(ctx)

    monkeypatch.setitem(AGENTS, "develop", develop_then_voided)
    with get_connection() as conn:
        update(conn, "runs", rid, status="running", current_step="A03")
    controller.advance(rid)
    assert gitops.git(root, "rev-parse", "HEAD") == base and not (root / "old.txt").exists()


def test_feedback_skips_test_failures_already_fixed(client, monkeypatch):
    """A03이 검사 실패를 고친 뒤 G3 반려로 다시 개발하면, 그 전 검사의 실패는 다시 넘기지 않는다."""
    pid, rid, kim, park = _failed_run(client, monkeypatch)
    with get_connection() as conn:
        run = {**controller.get_run(conn, rid), "current_step": "A03"}
        assert any("실패" in f for f in controller._feedback(conn, run))  # 검사 뒤 처음 다시 개발: 실패를 넘긴다

        # A03이 고쳐 새 후보를 만들었다 (그 뒤 G3 반려로 다시 A03)
        controller._add_step(conn, run, "A03", "completed", "수정")
        assert not any("실패" in f for f in controller._feedback(conn, run))


def test_redeploy_keeps_criteria_confirmed_by_hand(client, monkeypatch):
    """직접 확인해 통과로 본 조건은 재배포 G4에서도 '직접 확인'으로 보이고, 재배포 실행은 화면에 재배포로 알린다."""
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    assert ok(client.get(f"/api/projects/{pid}/run", headers=choi))["redeploy"] is False
    _approve_g4(client, rid, choi)
    with get_connection() as conn:  # 원래 실행: 한 조건이 실패였고 개발 담당이 직접 확인해 통과로 봤다
        run = controller.get_run(conn, rid)
        row = fetch_one(conn, "select * from test_results where run_id = ? and phase = 'pre' order by id limit 1", (rid,))
        update(conn, "test_results", row["id"], result="fail")
        conn.execute(
            "insert into test_overrides (run_id, ac_id, sha, user_id, reason, created_at) values (?, ?, ?, ?, ?, ?)",
            (rid, row["ac_id"], run["tested_sha"], _user_id("kim"), "화면에서 확인", "2026-12-01T00:00:00"),
        )

    re = ok(client.post(f"/api/runs/{rid}/redeploy", headers=choi), 201)
    g4 = ok(client.get(f"/api/approvals/{re['approval_id']}", headers=choi))["g4"]
    assert [r["ac_id"] for r in g4["results"] if r.get("confirmed")] == [row["ac_id"]]
    assert ok(client.get(f"/api/projects/{pid}/run", headers=choi))["redeploy"] is True


def test_message_sent_while_a01_works_still_counts_as_processing(client, monkeypatch):
    """A01이 도는 사이에 온 메시지는 그 A01이 끝난 뒤에도 '반영 중'이라 확정할 수 없다."""
    from services import planning

    kim = login(client, "kim")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "메모장"}, headers=kim), 202)

    real = AGENTS["plan"]

    def slow_plan(inp):
        out = real(inp)
        with get_connection() as conn:  # A01이 입력을 읽은 뒤에 사용자가 메시지를 하나 더 보냈다
            insert(conn, "messages", project_id=pid, sender="user", user_id=_user_id("kim"), kind="revision", body="제목도 넣어 줘")
        return out

    monkeypatch.setitem(AGENTS, "plan", slow_plan)
    planning.run_a01(pid)
    with get_connection() as conn:
        assert planning.processing(conn, pid) is True
        assert "반영하는 중" in " ".join(planning.confirm_blockers(conn, pid))
    monkeypatch.setitem(AGENTS, "plan", real)
    planning.run_a01(pid)
    with get_connection() as conn:
        assert planning.processing(conn, pid) is False


def test_change_request_impact_follows_the_version_being_confirmed(client, monkeypatch):
    """변경 요청을 분석한 뒤 대화로 기획서를 더 고쳤으면, 확정할 때 그 버전으로 영향을 다시 계산한다."""
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    monkeypatch.setitem(AGENTS, "plan", _same_plan)
    cid = ok(client.post(f"/api/projects/{pid}/change-requests", json={"text": "문구만 다듬어 줘"}, headers=kim), 201)["id"]
    with get_connection() as conn:
        assert fetch_one(conn, "select impact from change_requests where id = ?", (cid,))["impact"]["rerun_steps"] == []

    monkeypatch.setitem(AGENTS, "plan", stubs.plan)  # 이번에는 기획서가 실제로 바뀐다
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "revision", "body": "예약은 최대 2시간까지만 되게 해 줘."}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    new_rid = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]
    with get_connection() as conn:
        cr = fetch_one(conn, "select * from change_requests where id = ?", (cid,))
    assert new_rid is not None and cr["status"] == "rerunning" and cr["impact"]["rerun_steps"]
    assert ok(client.get(f"/api/change-requests/{cid}", headers=kim))["to_version"] == plan["version"]


def test_voided_rerun_closes_its_change_request(client, monkeypatch):
    """변경 요청의 재실행이 다음 변경 요청 때문에 무효가 되면, 앞선 변경 요청은 '재실행 중'으로 남지 않는다."""
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    with get_connection() as conn:
        cid = insert(conn, "change_requests", project_id=pid, requested_by=_user_id("kim"), request_text="x",
                     from_version_id=1, status="rerunning")
        update(conn, "runs", rid, change_request_id=cid)
        controller.void_active_run(conn, pid)
        assert fetch_one(conn, "select status from change_requests where id = ?", (cid,))["status"] == "done"


def test_a01_result_that_cannot_be_saved_is_recorded_as_failed(client, monkeypatch):
    """A01 결과를 저장하다 실패하면 실패로 남겨, 처리 중으로 남아 A01을 계속 다시 부르지 않게 한다."""
    from services import artifacts, planning

    kim = login(client, "kim")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    with get_connection() as conn:
        insert(conn, "messages", project_id=pid, sender="user", user_id=_user_id("kim"), kind="description", body="메모장")

    def locked(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(artifacts, "write_planning", locked)
    planning.run_a01(pid)
    with get_connection() as conn:
        assert planning.processing(conn, pid) is False
        assert "database is locked" in planning.last_a01_error(conn, pid)
        last = fetch_one(conn, "select body from messages where project_id = ? order by id desc limit 1", (pid,))
    assert "저장하지 못했어요" in last["body"]


def test_cancel_change_request_restores_confirmed_planning(client, monkeypatch):
    """분석이 끝난 변경 요청을 취소하면 기획서가 변경 전 확정본으로 돌아가고, 막혀 있던 승인과 새 변경 요청을 할 수 있다."""
    pid, rid, kim, choi = _to_g4(client, monkeypatch)
    before = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    restored = []
    monkeypatch.setitem(AGENTS, "plan_restore", restored.append)
    cid = ok(client.post(f"/api/projects/{pid}/change-requests", json={"text": "예약은 최대 2시간까지만 되게 해 줘."}, headers=kim), 201)["id"]
    detail = ok(client.get(f"/api/change-requests/{cid}", headers=kim))
    assert detail["status"] == "awaiting_approval" and detail["can_cancel"] is True
    assert ok(client.get(f"/api/change-requests/{cid}", headers=choi))["can_cancel"] is False
    err(client.post(f"/api/change-requests/{cid}/cancel", headers=choi), 403)

    ok(client.post(f"/api/change-requests/{cid}/cancel", headers=kim))
    assert restored == [pid]
    after = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    assert after["status"] == "confirmed" and after["hash"] == before["hash"] and after["version"] > before["version"]
    assert ok(client.get(f"/api/change-requests/{cid}", headers=kim))["status"] == "rejected"
    err(client.post(f"/api/change-requests/{cid}/cancel", headers=kim), 409, "재확정을 기다리는")
    with get_connection() as conn:
        assert not fetch_one(conn, "select id from approval_requests where project_id = ? and gate = 'G1' and status = 'pending'", (pid,))

    _approve_g4(client, rid, choi)  # 막혀 있던 배포 승인을 할 수 있다
    assert ok(client.get(f"/api/projects/{pid}/run", headers=kim))["status"] == "done"
    ok(client.post(f"/api/projects/{pid}/change-requests", json={"text": "다른 변경"}, headers=kim), 201)


def test_nothing_ran_can_retest_a04_without_redevelop(client, monkeypatch):
    """테스트가 하나도 돌지 않으면(테스트 환경 문제) 수정 반복으로 세지 않고, A03 없이 A04만 다시 검사할 수 있다."""
    calls = {"test": 0, "develop": 0}

    def nothing_ran(ctx, phase, sha, url=None):
        calls["test"] += 1
        if calls["test"] == 1:
            return {"sha": sha, "results": [{"ac_id": c["id"], "result": "not_run"} for c in ctx["criteria"]], "summary": "미실행"}
        return stubs.test(ctx, phase, sha, url)

    def develop(ctx):
        calls["develop"] += 1
        return stubs.develop(ctx)

    monkeypatch.setitem(AGENTS, "test", nothing_ran)
    monkeypatch.setitem(AGENTS, "develop", develop)
    kim, park = login(client, "kim"), login(client, "park")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "park", "roles": ["developer"]}, headers=kim), 201)
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "메모장"}, headers=kim), 202)
    q = next(q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open")
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "나", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    with get_connection() as conn:
        update(conn, "projects", pid, has_ui=0)
    rid = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]

    st = ok(client.get(f"/api/projects/{pid}/run", headers=park))
    assert st["status"] == "failed" and st["failure"]["nothing_ran"] is True and st["failure"]["kind"] == "test_failed"
    assert st["retry"]["count"] == 0  # 수정 반복으로 세지 않는다
    developed = calls["develop"]
    ok(client.post(f"/api/runs/{rid}/retry", json={"retest": True}, headers=park))
    st = ok(client.get(f"/api/projects/{pid}/run", headers=park))
    assert calls["develop"] == developed and calls["test"] == 2  # A03 없이 A04만 다시
    assert st["status"] == "waiting_approval" and st["waiting"]["gate"] == "G4"


def test_retest_is_refused_when_tests_actually_failed(client, monkeypatch):
    monkeypatch.setitem(AGENTS, "test", failing_test)
    kim, park = login(client, "kim"), login(client, "park")
    pid = ok(client.post("/api/projects", json={"name": "p"}, headers=kim), 201)["id"]
    ok(client.post(f"/api/projects/{pid}/members", json={"login_id": "park", "roles": ["developer"]}, headers=kim), 201)
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "메모장"}, headers=kim), 202)
    q = next(q for q in ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"] if q["status"] == "open")
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "나", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    with get_connection() as conn:
        update(conn, "projects", pid, has_ui=0)
    rid = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]
    assert "nothing_ran" not in ok(client.get(f"/api/projects/{pid}/run", headers=park))["failure"]
    err(client.post(f"/api/runs/{rid}/retry", json={"retest": True}, headers=park), 409, "하나도 돌지 않은")
