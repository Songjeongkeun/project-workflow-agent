"""3.5 실행: 상태, 범위 확인, 다시 시도, 목록, 기록, 재배포."""

import threading
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, File, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

import config
from agents import AGENTS
from db import fetch_all, fetch_one, get_connection, update
from services import agent_screen, artifacts, controller, jobs, members, planning, publish, sessions, views


router = APIRouter(prefix="/api", tags=["runs"])

MAX_CSS_BYTES = 100000

def _run_for_member(conn, run_id: int, user: dict) -> dict:
    run = controller.get_run(conn, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="없는 실행입니다.")
    members.require_member(conn, run["project_id"], user["id"])
    return run


@router.get("/projects/{pid}/run")
def run_status(pid: int, request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        project, _ = members.project_access(conn, pid, user)
        return views.run_view(conn, project, user["id"])


# ── 에이전트 화면 ─────────────────────────────────────────


MAX_SAY = 1000  # A03 요청·A04 질문 한 번의 글자 수. 둘 다 그대로 모델 입력에 들어가 비용이 된다


class SayRequest(BaseModel):
    body: str

    def text(self) -> str:
        text = self.body.strip()
        if not text:
            raise HTTPException(status_code=400, detail="내용을 입력해 주세요.")
        if len(text) > MAX_SAY:
            raise HTTPException(status_code=400, detail=f"{MAX_SAY:,}자 이내로 써 주세요.")
        return text


# 답을 기다리는 A04 질문이 있는 프로젝트. 한 프로젝트에서는 한 번에 하나만 묻는다 (중복 클릭, 동시 질문)
_asking: set[int] = set()
_asking_lock = threading.Lock()


def _latest_run(conn, pid: int) -> dict:
    run = views.latest_run(conn, pid)
    if run is None:
        raise HTTPException(status_code=409, detail="아직 실행을 시작하지 않았습니다.")
    return run


@router.get("/projects/{pid}/agents/{agent}")
def agent_view(pid: int, agent: Literal["A02", "A03", "A04", "A06", "A05"], request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        project, _ = members.project_access(conn, pid, user)
        return agent_screen.agent_view(conn, project, views.latest_run(conn, pid), agent)


@router.post("/projects/{pid}/agents/A03/messages", status_code=202)
def ask_developer(pid: int, body: SayRequest, request: Request):
    """개발 담당의 수정 요청 → A03이 코드를 고치고 다시 검사한다."""
    text = body.text()
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        members.project_access(conn, pid, user)
        members.require_role(conn, pid, user["id"], "developer")
        run = _latest_run(conn, pid)
        controller.redo(conn, run, "A03")
        agent_screen.say(conn, pid, run["id"], "A03", user["id"], text)
    jobs.submit_run(run["id"])
    return {"status": "running"}


@router.post("/projects/{pid}/agents/A04/messages")
def ask_tester(pid: int, body: SayRequest, request: Request):
    """검사 결과에 대한 질문. A04가 검사 기록을 보고 답한다 (유료 모델 호출).

    개발·배포 담당만 묻는다 ("다시 검사"와 같은 기준). 다른 역할은 화면과 지난 대화를 보기만 한다.
    """
    text = body.text()
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        project, roles = members.project_access(conn, pid, user)
        if not {"developer", "deployer"} & set(roles):
            raise HTTPException(status_code=403, detail="개발이나 배포 담당만 질문할 수 있습니다.")
        run = _latest_run(conn, pid)
        report = agent_screen.test_report(conn, project, run)
    with _asking_lock:
        if pid in _asking:
            raise HTTPException(status_code=409, detail="앞 질문에 답하는 중입니다. 답이 온 뒤에 물어봐 주세요.")
        _asking.add(pid)
    try:
        answer = AGENTS["answer"](text, report)  # 에이전트는 DB 연결 밖에서 부른다
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"답을 받지 못했습니다. {e}") from None
    finally:
        with _asking_lock:
            _asking.discard(pid)
    with get_connection() as conn:
        agent_screen.say(conn, pid, run["id"], "A04", user["id"], text)
        agent_screen.say(conn, pid, run["id"], "A04", None, answer)
    return {"answer": answer}


@router.post("/projects/{pid}/agents/A04/retest", status_code=202)
def retest(pid: int, request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        _, roles = members.project_access(conn, pid, user)
        if not {"developer", "deployer"} & set(roles):
            raise HTTPException(status_code=403, detail="개발이나 배포 담당만 다시 검사할 수 있습니다.")
        run = _latest_run(conn, pid)
        controller.redo(conn, run, "A04")
    jobs.submit_run(run["id"])
    return {"status": "running"}


class OverrideRequest(BaseModel):
    ac_id: str
    reason: str


@router.post("/projects/{pid}/agents/A04/override")
def override_test(pid: int, body: OverrideRequest, request: Request):
    """실패한 완료 조건을 개발 담당이 직접 확인하고 통과로 본다. 실행은 멈춘 그대로이고, ready면 확정할 수 있다."""
    reason = body.reason.strip()[:500]
    if not reason:
        raise HTTPException(status_code=400, detail="확인한 내용을 적어 주세요.")
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        members.project_access(conn, pid, user)
        run = _latest_run(conn, pid)
        ready = controller.override_test(conn, run, user["id"], body.ac_id, reason)
        agent_screen.say(conn, pid, run["id"], "A04", user["id"], f"{body.ac_id}을 직접 확인하고 통과로 바꿨습니다. {reason}")
    return {"ready": ready}


@router.post("/projects/{pid}/agents/A04/confirm")
def confirm_tests(pid: int, request: Request):
    """사람이 직접 확인한 것까지 쳐서 필수 완료 조건이 모두 통과면 검사 결과를 확정하고 실행을 이어 간다."""
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        members.project_access(conn, pid, user)
        run = _latest_run(conn, pid)
        controller.confirm_tests(conn, run, user["id"])
        agent_screen.say(conn, pid, run["id"], "A04", user["id"], "검사 결과를 확정했습니다.")
    publish.publish(pid, "A04", run["id"])  # 검사한 커밋을 A04 브랜치에 올린다
    jobs.submit_run(run["id"])
    return {"resumed": True}


class QaPick(BaseModel):
    index: int
    comment: str = ""


class QaReviewRequest(BaseModel):
    sha: str
    picks: list[QaPick]


@router.post("/projects/{pid}/agents/A06/review", status_code=202)
def review_qa(pid: int, body: QaReviewRequest, request: Request):
    """QA 결함 확인: 고른 결함을 의견과 함께 A03으로 보내 고치게 하거나, 하나도 고르지 않으면 배포 승인(G4)으로 넘긴다."""
    if any(len(p.comment.strip()) > controller.MAX_QA_COMMENT for p in body.picks):
        raise HTTPException(status_code=400, detail=f"의견은 결함마다 {controller.MAX_QA_COMMENT:,}자 이내로 써 주세요.")
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        members.project_access(conn, pid, user)
        run = _latest_run(conn, pid)
        saved = controller.review_qa(conn, run, user["id"], body.sha, [p.model_dump() for p in body.picks])
        if saved:
            lines = [f"- {p['id']} {p['name']}" + (f": {p['comment']}" if p["comment"] else "") for p in saved]
            agent_screen.say(conn, pid, run["id"], "A06", user["id"], f"QA 결함 {len(saved)}건을 개발로 보냈습니다.\n" + "\n".join(lines))
        else:
            agent_screen.say(conn, pid, run["id"], "A06", user["id"], "QA 결함을 확인했고, 고치지 않고 배포 승인으로 넘겼습니다.")
    jobs.submit_run(run["id"])
    return {"status": "running", "next": "A03" if saved else "G4"}


@router.post("/projects/{pid}/remind", status_code=202)
def remind(pid: int, request: Request):
    """기다리는 담당에게 Slack으로 다시 알린다."""
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        project, _ = members.project_access(conn, pid, user)
        agent_screen.remind(conn, project, views.latest_run(conn, pid))
    return {"status": "pending"}

def style_path(pid: int):
    """디자인 담당이 올린 CSS를 두는 곳 (A02가 화면 계획을 두는 폴더와 같다.)"""
    return config.DATA_DIR / "design_agent" / f"p{pid}_style.css"

@router.post("/runs/{rid}/style")
def upload_style(rid: int, request: Request, file: UploadFile = File(...)):
    """범위 확인을 기다리는 동안 디자인 기준 CSS를 받는다. 다시 올리면 수정"""
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        run = _run_for_member(conn, rid, user)
        members.require_role(conn, run["project_id"], user["id"], "designer")
        if run["status"] != "waiting_input" or run["current_step"] != "A02_scope":
            raise HTTPException(status_code=409, detail="범위 확인을 기다리는 동안에만 올릴 수 있습니다.")

        name = file.filename or ""
        if not name.lower().endswith(".css"):
            raise HTTPException(status_code=400, detail="css 파일만 올릴 수 있습니다.")
        raw = file.file.read(MAX_CSS_BYTES + 1)
        if len(raw) > MAX_CSS_BYTES:
            raise HTTPException(status_code=413, detail="파일이 너무 큽니다.")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="파일을 읽을 수 없습니다. UTF-8로 저장해주세요.")
        if not text.strip():
            raise HTTPException(status_code=400, detail="빈 파일입니다.")

        path = style_path(run["project_id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

        style = {"name": name, "bytes": len(raw)}
        update(conn, "runs", rid, waiting_input={**run["waiting_input"], "style": style})
    return {"style": style}


@router.get("/projects/{pid}/screen-images")
def screen_images(pid: int, request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        members.project_access(conn, pid, user)
        return {"images": agent_screen.figma_images(conn, pid)}


@router.get("/projects/{pid}/code")
def code(pid: int, path: str, request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        members.project_access(conn, pid, user)
        return agent_screen.code_lines(conn, pid, path)


# ── 실행 기록 ─────────────────────────────────────────────


@router.get("/projects/{pid}/runs")
def list_runs(pid: int, request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        _, roles = members.project_access(conn, pid, user)
        rows = fetch_all(
            conn,
            """
            select r.*, p.version as plan_version
            from runs r
            join run_plans p on p.id = r.plan_id
            where r.project_id = ?
            order by r.id desc
            """,
            (pid,),
        )
        return {
            "runs": [
                {
                    "id": r["id"], "plan_version": r["plan_version"], "status": r["status"],
                    "started_at": r["created_at"], "finished_at": r["finished_at"],
                    "change_request_id": r["change_request_id"], "redeploy_of_run_id": r["redeploy_of_run_id"],
                    "can_redeploy": r["status"] == "done" and bool(r["tested_sha"]) and "deployer" in roles,
                }
                for r in rows
            ],
            "has_active_run": controller.active_run(conn, pid) is not None,
        }


@router.get("/projects/{pid}/runs/{rid}/qa/report")
def qa_report(pid: int, rid: int, request: Request):
    """A06 QA 보고서 PDF."""
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        run = _run_for_member(conn, rid, user)
    if run["project_id"] != pid:
        raise HTTPException(status_code=404, detail="없는 실행입니다.")
    qa = controller.load_qa(run)
    path = Path(qa["report_path"]) if qa and qa.get("report_path") else None
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail="QA 보고서가 없습니다.")
    return FileResponse(path, media_type="application/pdf", filename=f"QA_p{pid}_run{rid}.pdf")


@router.get("/runs/{rid}")
def run_detail(rid: int, request: Request):
    """추적 경로, 검사 결과, 승인 이력, 토큰 사용량 (07 4.8)."""
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        run = _run_for_member(conn, rid, user)
        plan = controller.get_plan(conn, run["plan_id"])
        pv = artifacts.get_version(conn, plan["input_versions"]["planning"]["id"])

        # 이 실행의 근거가 된 원문 메시지
        sources = sorted({e["message_id"] for e in artifacts.planning_bundle(pv).get("evidence", [])})
        if run["change_request_id"]:
            cr = fetch_one(conn, "select source_message_id from change_requests where id = ?", (run["change_request_id"],))
            if cr and cr["source_message_id"]:
                sources.append(cr["source_message_id"])

        tests = fetch_all(conn, "select * from test_results where run_id = ? order by id", (rid,))
        history = fetch_all(
            conn,
            """
            select r.gate, a.role, a.decision, a.comment, a.created_at, u.name as approver
            from approval_requests r
            join approvals a on a.request_id = r.id
            left join users u on u.id = a.approver_id
            where r.run_id = ? or (r.gate = 'G1' and r.target_version_id = ?)
            order by a.id
            """,
            (rid, pv["id"]),
        )
        usage = fetch_all(
            conn,
            """
            select agent, sum(input_tokens) as input_tokens, sum(output_tokens) as output_tokens
            from run_steps where run_id = ? group by agent order by agent
            """,
            (rid,),
        )
        return {
            "id": run["id"],
            "project_id": run["project_id"],
            "status": run["status"],
            "trace": {
                "deployment_id": run["deployment_id"], "deployment_url": run["deployment_url"],
                "sha": run["pushed_sha"] or run["tested_sha"],
                "plan_version": plan["version"], "planning_version": pv["version"],
                "change_request_id": run["change_request_id"], "redeploy_of_run_id": run["redeploy_of_run_id"],
                "source_message_ids": sources, "target": plan["target"],
            },
            "test_results": [
                {"ac_id": t["ac_id"], "result": t["result"], "phase": t["phase"], "sha": t["sha"], "evidence_path": t["evidence_path"],
                 "reason": t["reason"]}
                for t in tests
            ],
            "approvals": [{**h, "approver": h["approver"] or "(승계)"} for h in history],
            "usage": usage,
        }


@router.post("/runs/{rid}/scope-confirm")
def scope_confirm(rid: int, request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        run = _run_for_member(conn, rid, user)
        controller.scope_confirm(conn, run, user["id"])
    jobs.submit_run(rid)
    return {"status": "running"}


class RetryRequest(BaseModel):
    retest: bool = False  # 테스트가 하나도 돌지 않은 A04를 A03 없이 다시 검사


@router.post("/runs/{rid}/retry")
def retry(rid: int, request: Request, body: RetryRequest | None = None):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        run = _run_for_member(conn, rid, user)
        controller.retry(conn, run, user["id"], retest=bool(body and body.retest))
    jobs.submit_run(rid)
    return {"status": "running"}


@router.post("/runs/{rid}/redeploy", status_code=201)
def redeploy(rid: int, request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        run = _run_for_member(conn, rid, user)
        planning.require_no_change(conn, run["project_id"], "다시 배포할")
        new_run_id, approval_id = controller.redeploy(conn, run, user["id"])
        return {"run_id": new_run_id, "approval_id": approval_id}
