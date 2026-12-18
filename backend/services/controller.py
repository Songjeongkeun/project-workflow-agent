"""실행 제어기 (LangGraph). G1 확정 뒤 실행 계획에 따라 에이전트를 부르고 승인 지점에서 멈춘다.

단계 순서 (화면이 있는 프로젝트):
    A02_scope(범위 확인 대기) → A02 → G2 → A03 → G3(계획 밖 변경이 있을 때만) → A04 → A06(QA) → G4 → A05(배포와 배포 확인) → 완료
    A06에서 결함이 나오면 개발 담당의 확인을 기다린다(waiting_input, type qa_review). 고칠 결함을 골라 의견과 함께
    A03으로 보내거나(→ A04 → A06을 다시 거친다), 고치지 않고 G4로 넘긴다. 결함이 없으면 바로 G4로 간다.

- 단계 하나가 그래프의 노드 하나다. 노드는 일을 마치면 다음 단계(state["step"])를 정하고,
  승인·입력 대기, 실패, 완료면 state["stop"]에 이유를 넣어 그래프를 끝낸다.
- 지금 단계는 DB의 runs.current_step에 저장한다. 그래서 승인 버튼을 누르면 그 단계부터 그래프를 다시 실행하면 된다.
- 에이전트를 부르는 동안에는 DB 연결을 열어 두지 않는다. 결과를 쓰기 전에 실행이 그사이 무효가 됐는지 다시 확인한다.
"""

import json
import logging
import textwrap
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict

from fastapi import HTTPException
from langgraph.graph import END, START, StateGraph

import config
from agents import AGENTS
from db import fetch_all, fetch_one, get_connection, insert, now, update, update_if, write_lock
from services import approvals, artifacts, members, notify, publish, releases
from workspace_server import gitops
from workspace_server.guards import workspace_dir

log = logging.getLogger(__name__)

# 단계 → 담당 에이전트 (실행 상태 화면에 보일 이름)
STEP_AGENT = {
    "A02_scope": "A02", "A02": "A02", "G2": "A02",
    "A03": "A03", "G3": "A03",
    "A04": "A04", "A06": "A06", "G4": "A04",
    "A05": "A05",
}
# 에이전트 → 실패했을 때 [다시 시도]를 누를 역할
STEP_ROLE = {"A01": "planner", "A02": "designer", "A03": "developer", "A04": "developer", "A05": "deployer", "A06": "developer"}
GATE_STEPS = ("G2", "G3", "G4")
ACTIVE = ("running", "waiting_input", "waiting_approval", "failed")
BRANCH_STEPS = ("A02", "A03", "A04", "A06", "A05")
# A03 어댑터가 작업 계획과 상관없이 직접 쓰는 파일 (배포 설정, API 명세서 PDF). G3의 계획 밖 변경으로 보지 않는다
ORBIT_WRITTEN = ("docker-compose.yml", "docs/API_명세서.pdf")

# ── 조회 ──────────────────────────────────────────────────


def get_run(conn, run_id: int) -> dict | None:
    return fetch_one(conn, "select * from runs where id = ?", (run_id,))


def get_plan(conn, plan_id: int) -> dict:
    return fetch_one(conn, "select * from run_plans where id = ?", (plan_id,))


def active_run(conn, project_id: int) -> dict | None:
    marks = ", ".join("?" for _ in ACTIVE)
    return fetch_one(
        conn,
        f"select * from runs where project_id = ? and status in ({marks}) order by id desc limit 1",
        (project_id, *ACTIVE),
    )


def sequence(steps: list[str]) -> list[str]:
    """실행 계획의 에이전트 목록으로 단계 순서를 만든다."""
    seq = []
    if "A02" in steps:
        seq += ["A02_scope", "A02", "G2"]
    if "A03" in steps:
        seq += ["A03", "G3"]
    if "A04" in steps:
        seq += ["A04"]
    if "A06" in steps:
        seq += ["A06"]
    return seq + ["G4", "A05"]


def next_step(plan: dict, step: str) -> str | None:
    seq = sequence(plan["steps"])
    i = seq.index(step)
    return seq[i + 1] if i + 1 < len(seq) else None


# ── 실행 만들기 ───────────────────────────────────────────


def default_target(project: dict) -> dict:
    """실행 계획에 적을 게시·배포 대상. G4에서 배포 담당이 SHA와 함께 이것을 승인한다.

    프로젝트를 만들 때 GitHub 저장소를 만들었으면 그 저장소에, 아니면 공용 테스트 저장소(ORBIT_DEPLOY_REPOSITORY)에 올린다.
    """
    project_id = project["id"]
    return {
        "repository": project.get("repository") or config.DEPLOY_REPOSITORY,
        "branch": config.DEPLOY_BRANCH.format(project_id=project_id),
        "environment": config.DEPLOY_ENVIRONMENT,
        "url": f"http://{config.DEPLOY_HOST}:{config.DEPLOY_PORT_BASE + project_id}",
    }


def start_run(conn, project: dict, planning: dict, steps: list[str] | None = None, change_request_id: int | None = None) -> int:
    """실행 계획과 실행을 만든다. 진행 중인 실행이 있으면 409."""
    if active_run(conn, project["id"]) is not None:
        raise HTTPException(status_code=409, detail="이 프로젝트에 진행 중인 실행이 있습니다.")
    if steps is None:
        steps = (["A02"] if project["has_ui"] else []) + ["A03", "A04", "A06", "A05"]
    elif "A04" in steps and "A06" not in steps:
        # A06을 넣기 전에 분석한 변경 요청은 다시 할 단계에 QA가 없다. 테스트 뒤에는 늘 QA를 거친다
        steps = [s for x in steps for s in ([x, "A06"] if x == "A04" else [x])]

    prev = fetch_one(conn, "select version from run_plans where project_id = ? order by version desc limit 1", (project["id"],))
    gates = {"G3": "developer", "G4": "deployer"}
    if "A02" in steps:
        gates = {"G2": "designer", **gates}
    plan_id = insert(
        conn, "run_plans",
        project_id=project["id"], version=prev["version"] + 1 if prev else 1, steps=steps,
        input_versions={"planning": {"id": planning["id"], "version": planning["version"], "hash": planning["content_hash"]}},
        gates=gates, target=default_target(project), limits={"fix_retry": config.FIX_RETRY_LIMIT}, status="valid",
    )
    return insert(
        conn, "runs",
        project_id=project["id"], plan_id=plan_id, change_request_id=change_request_id,
        status="running", current_step=sequence(steps)[0],
    )


def void_active_run(conn, project_id: int) -> None:
    """변경 요청이 들어오면 진행 중인 실행을 무효로 한다 (C01)."""
    run = active_run(conn, project_id)
    if run is None:
        return
    update(conn, "runs", run["id"], status="void", finished_at=now())
    update(conn, "run_plans", run["plan_id"], status="void")
    approvals.void_run_requests(conn, run["id"])
    # 이 실행이 앞선 변경 요청의 재실행이었으면 그 변경 요청을 닫는다. 그 변경은 이미 확정본에 들어 있어
    # 새 실행이 함께 구현한다 (그대로 두면 목록에 계속 '재실행 중'으로 남는다)
    if run["change_request_id"]:
        update_if(conn, "change_requests", run["change_request_id"], {"status": "rerunning"}, status="done")


# ── 에이전트 부르기 ────────────────────────────────────────


def _context(conn, run: dict) -> dict:
    """A02~A05에 넘길 입력 (agents/schemas.py의 RunContext)."""
    plan = get_plan(conn, run["plan_id"])
    planning = artifacts.get_version(conn, plan["input_versions"]["planning"]["id"])
    bundle = artifacts.planning_bundle(planning)
    sp = artifacts.latest(conn, run["project_id"], "screen_plan", "confirmed") or artifacts.latest(conn, run["project_id"], "screen_plan")
    ts = artifacts.latest(conn, run["project_id"], "tech_spec")
    return {
        "project_id": run["project_id"],
        "run_id": run["id"],
        "planning": bundle["planning"],
        "criteria": bundle["criteria"],
        "screen_plan": artifacts.read_json(sp, "screen_plan.json") if sp else None,
        "tech_spec": artifacts.read_json(ts, "tech_spec.json") if ts else None,
        "candidate_sha": run["candidate_sha"],
        "feedback": _feedback(conn, run),
        "target": plan["target"],
        "redeploy": bool(run["redeploy_of_run_id"]),
    }


def _feedback(conn, run: dict) -> list[str]:
    """고쳐야 할 것: 에이전트가 마지막으로 끝난 뒤에 나온 반려 의견·개발 담당 요청과, 마지막 배포 전 검사에서 실패한 조건.

    마지막 완료 전에 나온 의견은 이미 반영했으므로 다시 넘기지 않는다 (같은 의견을 또 고치거나 옛 의견과 충돌하지 않게).
    """
    out = []
    agent = "A02" if (run["current_step"] or "").startswith("A02") else "A03"
    gates = ("G2",) if agent == "A02" else ("G3", "G4")
    done = fetch_one(
        conn, "select created_at from run_steps where run_id = ? and agent = ? and status = 'completed' order by id desc limit 1",
        (run["id"], agent),
    )
    since = done["created_at"] if done else ""
    marks = ", ".join("?" for _ in gates)
    rejected = fetch_all(
        conn,
        f"select * from approval_requests where run_id = ? and status = 'rejected' and gate in ({marks}) order by id",
        (run["id"], *gates),
    )
    for req in rejected:
        decision = approvals.decision_of(conn, req["id"])
        if decision and decision["comment"] and decision["created_at"] > since:
            out.append(f"{req['gate']} 반려: {decision['comment']}")

    if run["current_step"] == "A03":
        asked = fetch_all(
            conn, "select body from agent_messages where run_id = ? and agent = 'A03' and user_id is not null and created_at > ? order by id",
            (run["id"], since),
        )
        out += [f"개발 담당 요청: {m['body']}" for m in asked]
        out += _qa_feedback(conn, run, since)
        sha, results = _last_pre_results(conn, run)
        # 마지막 검사가 A03이 마지막으로 끝나기 전이면, 그 실패는 이미 고친 것이다
        # (예: 검사 실패 → A03 수정 → 계획 밖 변경으로 G3 반려 → 다시 A03)
        tested = fetch_one(conn, "select max(created_at) as t from test_results where run_id = ? and phase = 'pre' and sha = ?",
                           (run["id"], sha))
        if not tested or not tested["t"] or tested["t"] <= since:
            results = []
        # 사람이 직접 확인해 통과로 바꾼 조건은 고칠 것이 아니다. 필수가 아닌 조건은 표시해 필수부터 고치게 한다
        confirmed = confirmed_ids(conn, run["id"], sha)
        required = _required_ids(conn, run) if results else set()
        for r in results:
            if r["result"] == "fail" and r["ac_id"] not in confirmed:
                why = f": {r['reason']}" if r["reason"] else ""
                out.append(f"{r['ac_id']} 실패" + ("" if r["ac_id"] in required else " (선택 조건)") + why)
            elif r["result"] == "not_run" and r["ac_id"] in required and r["ac_id"] not in confirmed:
                why = f": {r['reason']}" if r["reason"] else ""
                out.append(f"{r['ac_id']} 미실행 (테스트가 돌지 않았습니다)" + why)
        # 테스트가 아예 돌지 못했으면(가져오기 오류, 의존성 설치 실패 등) A04가 남긴 실행 오류를 넘긴다
        if results:
            last = fetch_one(conn, "select error from run_steps where run_id = ? and agent = 'A04' and status = 'failed' "
                                   "and created_at > ? order by id desc limit 1", (run["id"], since))
            if last and last["error"] and "실행 오류" in last["error"]:
                out.append(f"A04 {last['error']}")
    return out


def _qa_feedback(conn, run: dict, since: str) -> list[str]:
    """개발 담당이 QA 결함 확인에서 골라 보낸 결함과 그 의견. A03이 마지막으로 끝난 뒤에 정한 것만 넘긴다
    (이미 고친 결함을 또 넘기지 않게). 고치지 않고 G4로 넘겼으면 넘길 결함이 없다.

    확인 단계를 넣기 전의 실행(정한 기록이 없음)은 예전처럼, A03 뒤에 한 QA의 결함을 모두 넘긴다.
    A03은 GitHub 이슈를 읽지 않으므로 이슈 본문(입력과 행동, 기대·실제 결과)을 그대로 넘긴다.
    본문이 없는 예전 QA 결과는 비고만 200자로 넘긴다.
    """
    if "A06" not in get_plan(conn, run["plan_id"])["steps"]:
        return []
    qa = load_qa(run)
    if not qa or qa.get("sha") != run["tested_sha"]:  # 지금 코드를 검사한 QA가 아니면 넘기지 않는다
        return []
    defects = qa.get("defects") or []
    review = last_qa_review(conn, run)
    if review is not None:
        if review["created_at"] <= since:
            return []
        return [_qa_defect_line(defects[p["index"]], p.get("comment")) for p in review["picks"] if p["index"] < len(defects)]
    done = fetch_one(
        conn, "select created_at from run_steps where run_id = ? and agent = 'A06' and status = 'completed' order by id desc limit 1",
        (run["id"],),
    )
    if not done or done["created_at"] <= since:
        return []
    return [_qa_defect_line(d) for d in defects]


def _qa_defect_line(d: dict, comment: str | None = None) -> str:
    """A03 수정 요청 한 줄. 본문은 목록 안에 들어가도록 두 칸 들여 쓰고, 개발 담당 의견은 맨 끝에 붙인다."""
    head = f"QA 결함 {d.get('id')} {d.get('name')}"
    if str(d.get("body") or "").strip():
        line = f"{head}:\n" + textwrap.indent(str(d["body"]).strip(), "  ")
    else:
        line = head + (f": {str(d['note'])[:200]}" if d.get("note") else "")
    if comment:
        line += "\n" + textwrap.indent(f"개발 담당 의견: {comment}", "  ")
    return line


def _call_agent(step: str, ctx: dict, run: dict) -> dict:
    if step == "A02_scope":
        return AGENTS["propose_scope"](ctx)
    if step == "A02":
        return AGENTS["design"](ctx)
    if step == "A03":
        return AGENTS["develop"](ctx)
    if step == "A04":
        return AGENTS["test"](ctx, "pre", run["candidate_sha"] or "")
    if step == "A06":
        return AGENTS["qa"](ctx, run["tested_sha"] or "")
    if step == "A05":
        return AGENTS["deploy"](ctx, run["tested_sha"] or "")
    raise ValueError(step)


# ── QA 결과 (A06) ─────────────────────────────────────────


def _qa_file(run: dict) -> Path:
    return config.DATA_DIR / "qa" / f"p{run['project_id']}" / f"run{run['id']}" / "result.json"


def save_qa(run: dict, out: dict) -> None:
    """마지막 QA 결과를 파일로 남긴다. 화면(QA 단계)과 G4 승인 요청이 읽는다."""
    path = _qa_file(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")


def load_qa(run: dict) -> dict | None:
    path = _qa_file(run)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


# ── 결과 저장 ─────────────────────────────────────────────


def _add_step(conn, run: dict, agent: str, status: str, summary: str, out: dict | None = None, links: list | None = None, error: str | None = None) -> None:
    usage = (out or {}).get("usage") or {}
    insert(
        conn, "run_steps",
        project_id=run["project_id"], run_id=run["id"], agent=agent, status=status, summary=summary,
        error=error, links=links, finished_at=now(),
        input_tokens=usage.get("input_tokens", 0), output_tokens=usage.get("output_tokens", 0),
    )


def _fail(conn, run: dict, step: str, reason: str, kind: str | None = None) -> None:
    agent = STEP_AGENT.get(step, step)
    failure = {"step": agent, "reason": reason, "role": STEP_ROLE.get(agent, "developer"), "can_retry": True}
    if kind:
        failure["kind"] = kind
    update(conn, "runs", run["id"], status="failed", failure=failure)
    _add_step(conn, run, agent, "failed", f"{agent} 실패", error=reason)
    notify.failed(conn, run, failure)  # 그 단계의 담당에게 Slack 알림


def _move(conn, run: dict, step: str) -> None:
    """다음 단계로 넘어간다."""
    update(conn, "runs", run["id"], current_step=next_step(get_plan(conn, run["plan_id"]), step))


def _record_tests(conn, run: dict, out: dict, phase: str) -> None:
    # 같은 커밋을 다시 검사했으면 결과를 바꾼다
    conn.execute("delete from test_results where run_id = ? and sha = ? and phase = ?", (run["id"], out["sha"], phase))
    for r in out["results"]:
        insert(
            conn, "test_results",
            run_id=run["id"], ac_id=r["ac_id"], result=r["result"], sha=out["sha"], phase=phase,
            evidence_path=r.get("evidence_path"), reason=_test_reason(r),
        )


MAX_TEST_REASON = 500


def _test_reason(r: dict) -> str | None:
    """A04가 남긴 실패·미실행 이유 (통과면 버린다). 길면 자른다."""
    reason = (r.get("reason") or "").strip()
    return reason[:MAX_TEST_REASON] if reason and r["result"] != "pass" else None


def confirmed_ids(conn, run_id: int, sha: str) -> set[str]:
    """그 커밋의 검사에서 사람이 직접 확인하고 통과로 본 완료 조건 ID."""
    rows = fetch_all(conn, "select ac_id from test_overrides where run_id = ? and sha = ?", (run_id, sha))
    return {r["ac_id"] for r in rows}


def _required_ids(conn, run: dict) -> set[str]:
    """필수 완료 조건(미정이 아닌 것)의 ID"""
    plan = get_plan(conn, run["plan_id"])
    criteria = artifacts.planning_bundle(artifacts.get_version(conn, plan["input_versions"]["planning"]["id"]))["criteria"]
    return {c["id"] for c in criteria if c.get("required") and c.get("origin") != "미정"}


def _all_required_pass(conn, run: dict, out: dict) -> bool:
    """필수 완료 조건(미정이 아닌 것)이 모두 통과했는지."""
    passed = {r["ac_id"] for r in out["results"] if r["result"] == "pass"}
    return _required_ids(conn, run) <= passed


def _deploy_problem(conn, run: dict, out: dict) -> str | None:
    """A05의 결과를 에이전트 말만 믿지 않고 승인 기록과 도구 기록으로 확인한다 (07 4.7). 문제가 없으면 None."""
    req = fetch_one(
        conn,
        "select * from approval_requests where run_id = ? and gate = 'G4' and status = 'approved' order by id desc limit 1",
        (run["id"],),
    )
    # 1. 검사한 커밋 = G4에서 승인한 커밋 = 올린 커밋
    if req is None or req["target_hash"] != run["tested_sha"] or out.get("pushed_sha") != run["tested_sha"]:
        return "배포한 커밋이 승인한 커밋과 다릅니다. 새 승인이 필요합니다."

    # 2. G4에서 승인한 대상 = 실행 계획의 대상 (저장소, 브랜치, 테스트 환경, 주소)
    target = get_plan(conn, run["plan_id"])["target"]
    if (req["deploy_target"] or {}) != target:
        return "승인한 배포 대상이 실행 계획과 다릅니다. 새 승인이 필요합니다."

    # 3. 배포 주소 = 승인한 테스트 환경의 주소 (예전 계획처럼 주소가 없으면 건너뛴다)
    if target.get("url") and (out.get("deployment_url") or "").rstrip("/") != target["url"].rstrip("/"):
        return f"배포 주소가 승인한 테스트 환경({target['url']})과 다릅니다."

    # 4. 실제로 올리고(git_push) 띄웠는가(deploy_local). 재배포는 올리지 않는다. 임시 A05는 둘 다 하지 않는다
    #    이번 G4 승인 뒤의 기록만 본다 (지난 시도에서 성공한 기록으로 통과하지 않게)
    if config.A05_AGENT == "deployer":
        decision = approvals.decision_of(conn, req["id"])
        since = decision["created_at"] if decision else req["created_at"]
        if not run["redeploy_of_run_id"] and not _tool_succeeded(conn, run, "git_push", since):
            return "게시(git_push)한 기록이 없습니다."
        if not _tool_succeeded(conn, run, "deploy_local", since):
            return "배포(deploy_local)한 기록이 없습니다."
    return None


def _tool_succeeded(conn, run: dict, tool: str, since: str = "") -> bool:
    """A05가 검사한 커밋으로 그 도구를 성공적으로 불렀는지 (since 이후의 tool_calls 기록).

    record()는 실행 중 오류도 allowed=1로 남기고 reason에 이유를 적으므로, reason이 없는 것만 성공이다.
    target 칸은 db.JSON_COLUMNS에 들어 있어 '"sha"'처럼 JSON 문자열로 저장되므로 같은 모양으로 비교한다.
    """
    row = fetch_one(
        conn,
        "select id from tool_calls where run_id = ? and agent = 'A05' and tool = ? "
        "and target = ? and allowed = 1 and reason is null and created_at >= ?",
        (run["id"], tool, json.dumps(run["tested_sha"], ensure_ascii=False), since),
    )
    return row is not None


def _apply(conn, run: dict, step: str, out: dict) -> None:
    """에이전트 결과를 DB에 저장하고 다음 단계를 정한다."""
    pid = run["project_id"]

    if step == "A02_scope":
        waiting = {"type": "scope_confirm", "role": "designer", **{k: out[k] for k in ("figma_file", "page", "frames", "changes")}}
        update(conn, "runs", run["id"], status="waiting_input", waiting_input=waiting)
        _add_step(conn, run, "A02", "needs_input", f"화면 {len(out['frames'])}개를 그리려고 합니다. 범위를 확인해 주세요.")
        notify.scope_waiting(conn, run, waiting)

    elif step == "A02":
        files = {
            "screen_plan.json": artifacts.dumps(out["screen_plan"]),
            "screens.json": artifacts.dumps({"screens": out["screens"], "check": out["check"]}),
        }
        artifacts.add_version(conn, pid, "screen_plan", files, "A02")
        links = [{"label": "Figma", "url": out["screens"][0]["figma_url"]}] if out["screens"] else []
        _add_step(conn, run, "A02", "completed", out["summary"], out, links)
        update(conn, "runs", run["id"], waiting_input=None)
        _move(conn, run, step)

    elif step == "A03":
        files = {"tech_spec.json": artifacts.dumps(out["tech_spec"]), "out_of_plan.json": artifacts.dumps(out.get("out_of_plan", []))}
        artifacts.add_version(conn, pid, "tech_spec", files, "A03")
        update(conn, "runs", run["id"], candidate_sha=out["candidate_sha"])
        _add_step(conn, run, "A03", "completed", out["summary"], out, [{"label": "기술 명세", "url": f"/projects/{pid}/runs/{run['id']}"}])
        notify.a03_done(conn, run, out)
        _move(conn, run, step)

    elif step == "A04":
        _record_tests(conn, run, out, "pre")
        if _all_required_pass(conn, run, out):
            update(conn, "runs", run["id"], tested_sha=out["sha"])
            _add_step(conn, run, "A04", "completed", out["summary"], out)
            _move(conn, run, step)
        else:
            # 실패 → 멈추고 개발 담당이 고른다: 직접 확인해 통과로 바꾸거나(override_test), 다시 개발(retry → A03)
            # 테스트가 하나도 돌지 않았으면(테스트 환경 문제일 수 있다) 수정 반복으로 세지 않고, A04만 다시 검사할 수도 있다
            nothing_ran = bool(out["results"]) and all(r["result"] == "not_run" for r in out["results"])
            count = run["retry_count"] + (0 if nothing_ran else 1)
            limit = get_plan(conn, run["plan_id"])["limits"].get("fix_retry", config.FIX_RETRY_LIMIT)
            update(conn, "runs", run["id"], retry_count=count)
            title = "검사가 돌지 않음" if nothing_ran else f"검사 실패 ({count}/{limit})"
            _add_step(conn, run, "A04", "failed", title, out, error=out["summary"])
            # kind: 다시 시도할 때 A03부터 다시 개발하라는 표시 (A04가 오류로 멈춘 것과 구분)
            if nothing_ran:
                reason, kind = (f"완료 조건 {len(out['results'])}개 모두 테스트가 돌지 않았습니다. 테스트 환경 문제라면 다시 검사하고, "
                                "코드 문제라면 다시 개발하거나 직접 확인해 통과로 바꿔 주세요."), "test_failed"
            elif count >= limit:
                reason, kind = f"수정 반복 {limit}회 한도에 닿았습니다.", "fix_limit"
            else:
                required = _required_ids(conn, run)
                failed = sum(1 for r in out["results"] if r["result"] == "fail")
                not_run = sum(1 for r in out["results"] if r["result"] == "not_run" and r["ac_id"] in required)
                what = f"완료 조건 {failed}개가 실패했습니다." if failed else ""
                if not_run:
                    what += f" 필수 완료 조건 {not_run}개는 테스트가 돌지 않았습니다."
                reason, kind = f"{what.strip()} 직접 확인해 통과로 바꾸거나 다시 개발해 주세요.", "test_failed"
            failure = {"step": "A04", "reason": reason, "role": "developer", "can_retry": True, "kind": kind}
            if nothing_ran:
                failure["nothing_ran"] = True  # 화면에 [다시 검사]를 함께 보인다 (retry(retest=True))
            update(conn, "runs", run["id"], status="failed", failure=failure)
            notify.failed(conn, run, failure)

    elif step == "A06":
        if out.get("sha") != run["tested_sha"]:
            _fail(conn, run, step, "QA가 검사한 커밋이 A04가 통과시킨 커밋과 다릅니다.")
            return
        save_qa(run, out)
        links = [{"label": "QA 보고서", "url": f"/api/projects/{pid}/runs/{run['id']}/qa/report"}] if out.get("report_path") else []
        links += [{"label": f"이슈 {i + 1}", "url": u} for i, u in enumerate(out.get("issue_urls", [])[:5])]
        _add_step(conn, run, "A06", "completed", out["summary"], out, links)
        defects = out.get("defects") or []
        if defects:
            # 결함이 있으면 개발 담당이 보고 정할 때까지 멈춘다 (review_qa)
            waiting = {"type": "qa_review", "role": "developer", "sha": out["sha"], "defect_count": len(defects)}
            update(conn, "runs", run["id"], status="waiting_input", waiting_input=waiting)
            notify.qa_review(conn, run, len(defects))
        else:
            _move(conn, run, step)

    elif step == "A05":
        problem = _deploy_problem(conn, run, out)
        if problem:
            # 승인 기록과 맞지 않는 배포: 다시 시도하면 A05가 아니라 G4 승인부터 다시 한다 (retry)
            _fail(conn, run, step, problem, kind=DEPLOY_CHECK)
            return
        # A05가 띄운 서비스의 응답과 커밋까지 확인했으므로(실패면 예외로 멈춤) 여기서 실행이 끝난다
        _add_step(conn, run, "A05", "completed", out["summary"], out, [{"label": "배포 주소", "url": out["deployment_url"]}])
        update(conn, "runs", run["id"], pushed_sha=out["pushed_sha"], deployment_id=out["deployment_id"],
               deployment_url=out["deployment_url"], deploy_check=out.get("check"), status="done", current_step=None, finished_at=now())
        notify.deployed(conn, get_run(conn, run["id"]), out.get("check", ""))
        _record_release(conn, get_run(conn, run["id"]))
        if run["change_request_id"]:
            update(conn, "change_requests", run["change_request_id"], status="done")


def _open_gate(conn, run: dict, gate: str) -> None:
    """승인 요청을 만들고 멈춘다. G3는 계획 밖 변경이 없으면 건너뛴다."""
    pid = run["project_id"]
    if gate == "G2":
        sp = artifacts.latest(conn, pid, "screen_plan")
        info = artifacts.read_json(sp, "screens.json")
        req = approvals.create_request(conn, pid, "G2", sp["content_hash"], run_id=run["id"], target_version_id=sp["id"], detail=info)
        notify.gate_opened(conn, run, "G2", req, f"기획서에 맞춰 화면 {len(info.get('screens', []))}개를 그렸습니다.")
    elif gate == "G3":
        ts = artifacts.latest(conn, pid, "tech_spec")
        # 1. A03이 만든 기술 명세에서 "바꿀 예정인 파일 폴더 목록을 꺼낸다"
        spec = artifacts.read_json(ts, "tech_spec.json") if ts else {}
        planned = spec.get("planned_paths", [])

        if config.USE_WORKSPACE:
            # 2. 후보 커밋에서 실제로 바뀐 파일 목록 (처음부터 후보 커밋까지)
            changed = gitops.changed_paths(workspace_dir(pid), run["candidate_sha"], spec.get("base_sha"))

            # 3. 바뀐 파일 중 계획 목록에 없는 것 (Orbit이 직접 쓰는 파일은 뺀다)
            out_of_plan = [
                {"path": p, "reason": "기술 명세의 바꿀 파일 목록에 없습니다."}
                for p in changed
                if p not in ORBIT_WRITTEN and not any(p == x or p.startswith(x.rstrip("/") + "/") for x in planned)
            ]
            kind = "changed"  # 실제로 바뀐 파일
        else:
            # workspace 서버를 안 쓸 때(지금 서버, 임시 에이전트, 테스트): A03이 돌려준 out_of_plan을 쓴다.
            # code_agent가 작업 계획 밖이라 쓰기를 거부한 파일이다. 커밋에는 들어 있지 않다
            out_of_plan = artifacts.read_json(ts, "out_of_plan.json") if ts else []
            kind = "refused"  # 쓰려다 막혀 쓰지 않은 파일

        # 4. 계획 밖 변경이 없으면 승인 없이 G3를 건너뜀
        if not out_of_plan:
            _move(conn, run, gate)
            return

        # 5. 있으면 개발 담당에게 승인 요청. 승인은 후보 커밋 SHA에 묶인다.
        req = approvals.create_request(
            conn, pid, "G3", run["candidate_sha"] or "", run_id=run["id"],
            detail={"changes": out_of_plan, "candidate_sha": run["candidate_sha"], "kind": kind},
        )
        what = (f"계획에 없던 파일 {len(out_of_plan)}개가 바뀌었습니다." if kind == "changed"
                else f"개발 에이전트가 작업 계획 밖 파일 {len(out_of_plan)}개를 쓰려다 쓰지 못했습니다.")
        notify.gate_opened(conn, run, "G3", req, what)
    elif gate == "G4":
        target = get_plan(conn, run["plan_id"])["target"]
        results = fetch_all(
            conn,
            "select ac_id, result from test_results where run_id = ? and phase = 'pre' and sha = ?",
            (run["id"], run["tested_sha"]),
        )
        # 사람이 직접 확인한 조건(실패, 또는 테스트가 돌지 않은 필수 조건): 검사 결과는 그대로 두고 표시만 붙인다
        confirmed = confirmed_ids(conn, run["id"], run["tested_sha"] or "")
        results = [{**r, "confirmed": True} if r["ac_id"] in confirmed and r["result"] in ("fail", "not_run") else r
                   for r in results]
        by_hand = sum(1 for r in results if r.get("confirmed"))
        passed = sum(1 for r in results if r["result"] == "pass")
        note = f" 통과하지 못한 {by_hand}개는 사람이 직접 확인했습니다." if by_hand else ""
        detail = {"sha": run["tested_sha"], "target": target, "results": results}
        qa = load_qa(run) if "A06" in get_plan(conn, run["plan_id"])["steps"] else None
        if qa and qa.get("sha") == run["tested_sha"]:
            detail["qa"] = {k: qa.get(k) for k in ("defect_count", "defects", "issue_urls", "security_status", "counts", "summary")}
            note += f" QA 결함 {qa.get('defect_count', 0)}건."
            review = last_qa_review(conn, run)
            if review is not None and not review["picks"]:
                detail["qa"]["review"] = {"by": review["name"], "at": review["created_at"]}
                note += " 개발 담당이 확인하고 고치지 않기로 했습니다."
        req = approvals.create_request(
            conn, pid, "G4", run["tested_sha"] or "", run_id=run["id"], deploy_target=target,
            detail=detail,
        )
        notify.gate_opened(
            conn, run, "G4", req,
            f"커밋 {(run['tested_sha'] or '')[:7]}을 배포합니다. 완료 조건 {len(results)}개 중 {passed}개를 통과했습니다.{note}",
        )
        notify.checks_ready(conn, run, run["tested_sha"] or "", results)  # Notion 검사 결과 페이지
    update(conn, "runs", run["id"], status="waiting_approval")


# ── LangGraph: 단계 하나 = 노드 하나 ──────────────────────


class RunState(TypedDict):
    run_id: int
    step: str  # 다음에 실행할 단계
    stop: str  # 멈춘 이유. 비어 있으면 계속 진행한다


NODES = ["A02_scope", "A02", "G2", "A03", "G3", "A04", "A06", "G4", "A05"]


def _next_state(conn, run_id: int) -> dict:
    """DB의 실행 상태를 보고 다음 노드를 정한다."""
    run = get_run(conn, run_id)
    if run["status"] == "running" and run["current_step"]:
        return {"step": run["current_step"], "stop": ""}
    return {"stop": run["status"]}


def _still_here(run: dict | None, step: str) -> bool:
    """그사이 실행이 무효가 되거나 다른 단계로 넘어가지 않았는지."""
    return run is not None and run["status"] == "running" and run["current_step"] == step


def _record_release(conn, run: dict) -> None:
    """배포가 끝난 실행의 배포 기록(번호와 문서 사본)을 만들고 Notion 배포 이력 게시를 쌓는다.
    실패해도 배포(실행 done)는 그대로 둔다."""
    try:
        plan = get_plan(conn, run["plan_id"])
        qa = load_qa(run) if "A06" in plan["steps"] else None
        release = releases.record(conn, run, plan, qa)
        notify.release(conn, run, release)
    except Exception:
        log.exception("배포 기록을 남기지 못했습니다: run=%s", run["id"])


def _publish_release(project_id: int, run_id: int) -> None:
    """배포 기록으로 GitHub 릴리스를 만들고 실행 기록에 남긴다 (PR 기록보다 먼저). 실패해도 실행은 done 그대로다."""
    try:
        result = releases.publish_github(project_id, run_id)
    except Exception:
        log.exception("GitHub 릴리스를 만들지 못했습니다: run=%s", run_id)
        return
    if result is None:
        return
    name = f"배포 v{result['number']}"
    with get_connection() as conn:
        write_lock(conn)
        run = get_run(conn, run_id)
        if result["url"]:
            _add_step(conn, run, "A05", "completed", f"{name} 기록 · GitHub 릴리스와 문서 PDF",
                      None, [{"label": f"릴리스 {name}", "url": result["url"]}])
        else:
            _add_step(conn, run, "A05", "failed", f"{name} 기록 · GitHub 릴리스 못 만듦", None, [], error=result["error"])


def _open_pull_requests(project_id: int, run_id: int) -> None:
    """배포까지 끝난 실행: 올린 브랜치마다 PR을 열고(설정하면 바로 병합하고) 실행 기록과 Slack에 남긴다.
    실패해도 실행은 done 그대로다."""
    try:
        prs = publish.open_pull_requests(project_id, run_id)
        if config.AUTO_MERGE_PRS and any(pr.get("number") for pr in prs):
            prs = publish.merge_pull_requests(project_id, run_id, prs)
    except Exception:
        log.exception("PR을 열거나 병합하지 못했습니다: run=%s", run_id)
        return
    opened = [pr for pr in prs if pr.get("url")]
    failed = [pr for pr in prs if pr["status"] == "failed"]
    if not opened and not failed:
        return  # 올린 브랜치가 없거나 main과 같다
    merged = [pr for pr in opened if pr.get("merge") in ("merged", "already")]
    merge_failed = [pr for pr in opened if pr.get("merge") == "failed"]
    summary = f"PR {len(opened)}건 열림" + (f", {len(failed)}건 실패" if failed else "")
    if config.AUTO_MERGE_PRS:
        summary += f" · main에 병합 {len(merged)}건" + (f", 병합 못 함 {len(merge_failed)}건" if merge_failed else "")
    errors = [f"{pr['branch']}: {pr.get('reason', '')}" for pr in failed]
    errors += [f"{pr['branch']} 병합: {pr.get('merge_reason', '')}" for pr in merge_failed]
    with get_connection() as conn:
        write_lock(conn)
        run = get_run(conn, run_id)
        _add_step(conn, run, "A05", "failed" if failed and not opened else "completed", summary,
                  None, [{"label": f"PR {pr['branch']}", "url": pr["url"]} for pr in opened],
                  error="; ".join(errors) or None)
        notify.pull_requests(conn, run, prs)


def _fail_on_error(run_id: int, step: str, e: Exception, what: str) -> dict:
    """단계 처리 중 예외가 나면 실행을 실패로 남긴다.

    실패로 바꾸지 않으면 실행이 running으로 남아 sweep이 15초마다 같은 단계를(유료 에이전트 호출까지) 되풀이한다.
    예외가 난 DB 작업은 get_connection이 되돌렸으므로 새 연결에서 기록한다.
    """
    log.exception("%s 실패: run=%s step=%s", what, run_id, step)
    with get_connection() as conn:
        write_lock(conn)  # 확인과 기록 사이에 변경 요청이 실행을 무효로 만들지 못하게
        run = get_run(conn, run_id)
        if _still_here(run, step):
            _fail(conn, run, step, str(e) or type(e).__name__)
    return {"stop": "failed"}


# 프로젝트 작업 공간(git 저장소)을 쓰는 단계. 한 프로젝트에서는 한 번에 하나만 돈다
WORKSPACE_STEPS = ("A03", "A04", "A06", "A05")
_ws_locks: dict[int, threading.Lock] = {}
_ws_locks_guard = threading.Lock()


@contextmanager
def _workspace_lock(project_id: int, step: str):
    """같은 프로젝트의 작업 공간을 두 실행이 동시에 쓰지 않게 한다.

    변경 요청으로 실행이 무효가 돼도 이미 돌고 있는 에이전트는 멈출 수 없다. 그사이 새 실행이 시작되면
    같은 폴더에서 파일을 쓰고 커밋하는 일이 겹치므로, 앞 에이전트가 끝날 때까지 기다리게 한다.
    """
    if step not in WORKSPACE_STEPS:
        yield
        return
    with _ws_locks_guard:
        lock = _ws_locks.setdefault(project_id, threading.Lock())
    with lock:
        yield


def _head(project_id: int) -> str | None:
    """작업 공간의 지금 커밋. 작업 공간이 없거나(임시 에이전트) 커밋이 없으면 None."""
    root = workspace_dir(project_id)
    if not (root / ".git").exists():
        return None
    try:
        return gitops.git(root, "rev-parse", "--verify", "HEAD")
    except RuntimeError:
        return None


def _voided(run_id: int) -> bool:
    """실행이 무효가 됐는지 (변경 요청으로 새 실행이 시작됨)."""
    with get_connection() as conn:
        run = get_run(conn, run_id)
    return run is not None and run["status"] == "void"


def _reset_workspace(project_id: int, sha: str) -> None:
    root = workspace_dir(project_id)
    gitops.git(root, "reset", "--hard", sha)
    gitops.git(root, "clean", "-fd")


def make_agent_node(step: str):
    def node(state: RunState) -> dict:
        run_id = state["run_id"]
        try:
            with get_connection() as conn:
                run = get_run(conn, run_id)
                if not _still_here(run, step):
                    return {"stop": "moved"}
                ctx = _context(conn, run)
        except Exception as e:  # 앞 단계 산출물을 읽지 못함
            return _fail_on_error(run_id, step, e, "입력 준비")

        try:
            with _workspace_lock(run["project_id"], step):
                if step in WORKSPACE_STEPS:
                    # 기다리는 동안 이 실행이 무효가 됐을 수 있다 (변경 요청으로 새 실행이 시작됨)
                    with get_connection() as conn:
                        if not _still_here(get_run(conn, run_id), step):
                            return {"stop": "moved"}
                if step == "A03":
                    publish.prepare_workspace(run["project_id"])  # 기준 커밋을 정하기 전에 작업 공간을 GitHub 기본 브랜치와 잇는다
                before = _head(run["project_id"]) if step in ("A03", "A04") else None
                out = _call_agent(step, ctx, run)  # 에이전트는 DB 연결 밖에서 부른다
                if before and _voided(run_id):
                    # 도는 사이 무효가 된 실행의 커밋을 새 실행이 이어받지 않게, 잠금을 풀기 전에 되돌린다
                    _reset_workspace(run["project_id"], before)
                    return {"stop": "moved"}
        except Exception as e:  # 에이전트 오류는 실행 실패로 기록한다
            return _fail_on_error(run_id, step, e, "에이전트")

        try:
            with get_connection() as conn:
                # 에이전트가 도는 동안 실행이 무효가 됐을 수 있다. 확인부터 반영까지 한 덩어리로 한다
                write_lock(conn)
                run = get_run(conn, run_id)
                if not _still_here(run, step):
                    return {"stop": "moved"}
                _apply(conn, run, step, out)
                state = _next_state(conn, run_id)
        except Exception as e:  # 결과 모양이 다르거나 저장 중 오류. 반영은 모두 되돌려졌다
            return _fail_on_error(run_id, step, e, "결과 반영")
        if step in BRANCH_STEPS:
            publish.publish(run["project_id"], step, run_id)
        if step == "A05" and state["stop"] == "done":
            _publish_release(run["project_id"], run_id)
            _open_pull_requests(run["project_id"], run_id)
        return state
    return node


def make_gate_node(gate: str):
    def node(state: RunState) -> dict:
        try:
            with get_connection() as conn:
                write_lock(conn)
                run = get_run(conn, state["run_id"])
                if not _still_here(run, gate):
                    return {"stop": "moved"}
                _open_gate(conn, run, gate)
                return _next_state(conn, state["run_id"])
        except Exception as e:  # 예: G3에서 git으로 바뀐 파일을 못 구함
            return _fail_on_error(state["run_id"], gate, e, "승인 요청")

    return node


def route_start(state: RunState) -> str:
    return state["step"]


def route_next(state: RunState) -> str:
    return END if state["stop"] else state["step"]


def build_run_graph():
    graph = StateGraph(RunState)
    for name in NODES:
        graph.add_node(name, make_gate_node(name) if name in GATE_STEPS else make_agent_node(name))

    # 시작 단계는 DB에 저장된 current_step으로 정한다 (승인 뒤 그 단계부터 이어서 실행)
    graph.add_conditional_edges(START, route_start, {name: name for name in NODES})
    for name in NODES:
        graph.add_conditional_edges(name, route_next, {**{n: n for n in NODES}, END: END})
    return graph.compile()


run_graph = build_run_graph()


def advance(run_id: int) -> None:
    """실행을 다음 멈출 곳(승인·입력 대기, 실패, 완료)까지 진행한다."""
    with get_connection() as conn:
        run = get_run(conn, run_id)
        if run is None or run["status"] != "running":
            return
        step = run["current_step"]
    run_graph.invoke({"run_id": run_id, "step": step, "stop": ""}, config={"recursion_limit": 100})


# ── 사람의 결정 ───────────────────────────────────────────


def on_decision(conn, req: dict, decision: str) -> int | None:
    """G2~G4 결정 뒤 실행을 움직인다. 진행할 실행 id를 돌려준다 (부르는 쪽이 커밋 뒤 advance를 부른다)."""
    if req["run_id"] is None:
        return None
    run = get_run(conn, req["run_id"])
    if run["status"] != "waiting_approval" or run["current_step"] != req["gate"]:
        return None
    if decision == "approve":
        if req["gate"] == "G2" and req["target_version_id"]:
            version = artifacts.get_version(conn, req["target_version_id"])
            artifacts.confirm(conn, version, version["content_hash"])
        _move(conn, run, req["gate"])
    elif run["redeploy_of_run_id"]:
        # 재배포 반려: 같은 커밋을 다시 올리는 실행이라 고칠 코드가 없다. A03으로 돌리면 A05가 재배포라서
        # GitHub에 올리지 않은 새 커밋을 배포하게 되므로, 재배포만 취소한다 (원래 실행과 실행 계획은 그대로)
        update(conn, "runs", run["id"], status="void", current_step=None, finished_at=now())
        # 배포 담당 본인이 반려한 것이라 Slack으로 알리지 않는다 (rejected 알림은 "코드를 다시 고친다"는 뜻)
        decision_row = approvals.decision_of(conn, req["id"])
        _add_step(conn, run, "A05", "failed", "재배포를 반려해 취소했습니다.",
                  error=(decision_row["comment"] if decision_row else None) or None)
        return None
    else:
        # 반려: 화면이면 다시 A02, 코드면 다시 A03
        update(conn, "runs", run["id"], current_step="A02" if req["gate"] == "G2" else "A03")
        if req["gate"] != "G2":  # G2 반려는 디자인 담당 본인이 A02 화면에서 보낸 수정 요청이라 알리지 않는다
            decision_row = approvals.decision_of(conn, req["id"])
            notify.rejected(conn, run, req, decision_row["comment"] if decision_row else None)
    update(conn, "runs", run["id"], status="running")
    return run["id"]


def scope_confirm(conn, run: dict, user_id: int) -> None:
    members.require_role(conn, run["project_id"], user_id, "designer")
    if run["status"] != "waiting_input" or run["current_step"] != "A02_scope":
        raise HTTPException(status_code=409, detail="범위 확인을 기다리는 실행이 아닙니다.")
    if not update_if(conn, "runs", run["id"], {"status": "waiting_input", "current_step": "A02_scope"},
                     current_step="A02", status="running"):
        raise HTTPException(status_code=409, detail="이미 확인했거나 무효가 된 실행입니다.")


def redo(conn, run: dict, step: str) -> None:
    """승인을 기다리는 실행을 개발(A03)이나 검사(A04)부터 다시 한다. 기다리던 승인 요청은 무효가 된다."""
    write_lock(conn)
    run = get_run(conn, run["id"])
    gates = ("G3", "G4") if step == "A03" else ("G4",)
    if run["status"] != "waiting_approval" or run["current_step"] not in gates or run["redeploy_of_run_id"]:
        raise HTTPException(status_code=409, detail="승인을 기다리는 동안에만 다시 할 수 있습니다.")
    if step not in get_plan(conn, run["plan_id"])["steps"]:
        raise HTTPException(status_code=409, detail="이번 실행에는 이 단계가 없습니다.")
    approvals.void_run_requests(conn, run["id"])
    update(conn, "runs", run["id"], current_step=step, status="running")
    if step == "A04":  # 지난 검사가 테스트 코드를 커밋했으므로 그 커밋부터 검사한다
        update(conn, "runs", run["id"], candidate_sha=run["tested_sha"])


# 검사 결과가 실패라서 멈춘 실행의 failure.kind (test_failed: 실패할 때마다, fix_limit: 수정 반복 한도에 닿음)
TEST_FAILED = ("test_failed", "fix_limit")
# A05 결과가 승인 기록과 맞지 않아 멈춘 실행의 failure.kind
DEPLOY_CHECK = "deploy_check"


def retry(conn, run: dict, user_id: int, retest: bool = False) -> None:
    """실패한 실행을 다시 움직인다. retest=True는 테스트가 하나도 돌지 않은 A04를 같은 커밋으로 다시 검사한다."""
    if run["status"] != "failed" or not run["failure"]:
        raise HTTPException(status_code=409, detail="실패한 실행이 아닙니다.")
    if retest and not (run["current_step"] == "A04" and run["failure"].get("nothing_ran")):
        raise HTTPException(status_code=409, detail="테스트가 하나도 돌지 않은 검사만 다시 검사할 수 있습니다.")
    role = run["failure"].get("role", "developer")
    if role not in members.require_member(conn, run["project_id"], user_id):
        raise HTTPException(status_code=403, detail=f"{members.role_label(role)} 담당만 다시 시도할 수 있습니다.")

    step = run["current_step"] or "A05"
    retry_count = run["retry_count"]
    if run["failure"].get("kind") in TEST_FAILED and step == "A04" and not retest:
        if run["failure"]["kind"] == "fix_limit":
            retry_count = 0  # 한도에 닿아 멈춘 수정 반복을 처음부터 다시 센다
        step = "A03"
    elif run["failure"].get("kind") == DEPLOY_CHECK:
        # "새 승인이 필요합니다": 같은 승인으로 다시 배포하지 않고 G4 승인 요청부터 다시 연다
        step = "G4"
    # 그 밖의 실패(에이전트 오류 등)는 실패한 단계부터 다시 한다
    if not update_if(conn, "runs", run["id"], {"status": "failed"},
                     status="running", failure=None, current_step=step, retry_count=retry_count):
        raise HTTPException(status_code=409, detail="이미 다시 시도했거나 무효가 된 실행입니다.")


def _stopped_by_tests(run: dict) -> bool:
    """검사 실패로 멈춘 실행인지 (A04가 오류로 멈춘 실행은 검사 결과가 없어 사람이 바꿀 수 없다)."""
    return run["status"] == "failed" and run["current_step"] == "A04" and (run["failure"] or {}).get("kind") in TEST_FAILED


def _last_pre_results(conn, run: dict) -> tuple[str, list[dict]]:
    """마지막 배포 전 검사의 커밋과 결과"""
    last = fetch_one(conn, "select sha from test_results where run_id = ? and phase = 'pre' order by id desc limit 1", (run["id"],))
    sha = last["sha"] if last else ""
    return sha, fetch_all(conn, "select ac_id, result, reason from test_results where run_id = ? and phase = 'pre' and sha = ?", (run["id"], sha))


def ready_to_confirm(conn, run: dict | None) -> bool:
    """검사 실패로 멈췄지만, 사람이 직접 확인한 것까지 치면 필수 완료 조건이 모두 통과인지 (검사 결과 확정 버튼)."""
    if run is None or not _stopped_by_tests(run):
        return False
    sha, results = _last_pre_results(conn, run)
    confirmed = confirmed_ids(conn, run["id"], sha)
    seen = [{**r, "result": "pass"} if r["ac_id"] in confirmed else r for r in results]
    return bool(results) and _all_required_pass(conn, run, {"results": seen})


def override_test(conn, run: dict, user_id: int, ac_id: str, reason: str) -> bool:
    """마지막 검사에서 실패한(또는 테스트가 돌지 않은 필수) 완료 조건을 사람이 직접 확인하고 통과로 본다.

    검사 실패로 멈춘 실행에서만 할 수 있다. 실행은 멈춘 그대로이고, 필수 완료 조건이 모두 통과가 되면
    True를 돌려준다. 다음 단계로는 개발 담당이 검사 결과를 확정해야(confirm_tests) 넘어간다.
    """
    members.require_role(conn, run["project_id"], user_id, "developer")
    write_lock(conn)
    run = get_run(conn, run["id"])
    if not _stopped_by_tests(run):
        raise HTTPException(status_code=409, detail="검사 실패로 멈춘 실행에서만 바꿀 수 있습니다.")
    sha, results = _last_pre_results(conn, run)
    # 실패한 조건, 또는 테스트가 돌지 않은 필수 조건만 사람이 직접 확인해 통과로 볼 수 있다
    required = _required_ids(conn, run)
    if not any(r["ac_id"] == ac_id and (r["result"] == "fail" or (r["result"] == "not_run" and ac_id in required)) for r in results):
        raise HTTPException(status_code=409, detail="마지막 검사에서 실패했거나 돌지 않은 필수 완료 조건이 아닙니다.")
    if ac_id in confirmed_ids(conn, run["id"], sha):
        raise HTTPException(status_code=409, detail="이미 통과로 바꾼 완료 조건입니다.")
    insert(conn, "test_overrides", run_id=run["id"], ac_id=ac_id, sha=sha, user_id=user_id, reason=reason)
    return ready_to_confirm(conn, run)


def confirm_tests(conn, run: dict, user_id: int) -> None:
    """사람이 직접 확인한 것까지 쳐서 필수 완료 조건이 모두 통과면, 검사 결과를 확정하고 다음 단계로 이어 간다."""
    members.require_role(conn, run["project_id"], user_id, "developer")
    write_lock(conn)
    run = get_run(conn, run["id"])
    if not _stopped_by_tests(run):
        raise HTTPException(status_code=409, detail="검사 실패로 멈춘 실행에서만 확정할 수 있습니다.")
    if not ready_to_confirm(conn, run):
        raise HTTPException(status_code=409, detail="아직 통과하지 않은 필수 완료 조건이 있습니다.")
    sha, _ = _last_pre_results(conn, run)
    confirmed = confirmed_ids(conn, run["id"], sha)
    step = next_step(get_plan(conn, run["plan_id"]), "A04")
    update(conn, "runs", run["id"], status="running", failure=None, tested_sha=sha, current_step=step)
    _add_step(conn, run, "A04", "completed", f"사람이 직접 확인한 {len(confirmed)}개를 포함해 필수 완료 조건이 모두 통과했습니다.")


# ── QA 결함 확인 (A06 뒤) ─────────────────────────────────

MAX_QA_COMMENT = 1000  # 결함 하나에 붙이는 의견의 글자 수. 그대로 A03 모델 입력에 들어간다


def qa_review_waiting(run: dict | None) -> bool:
    """QA에서 결함이 나와 개발 담당의 확인을 기다리는 실행인지."""
    return (run is not None and run["status"] == "waiting_input" and run["current_step"] == "A06"
            and (run["waiting_input"] or {}).get("type") == "qa_review")


def last_qa_review(conn, run: dict) -> dict | None:
    """지금 검사한 커밋(tested_sha)의 QA 결함을 개발 담당이 마지막으로 정한 기록 (정한 사람 이름 name 포함)."""
    return fetch_one(
        conn,
        "select q.*, u.name from qa_reviews q join users u on u.id = q.user_id "
        "where q.run_id = ? and q.sha = ? order by q.id desc limit 1",
        (run["id"], run["tested_sha"] or ""),
    )


def review_qa(conn, run: dict, user_id: int, sha: str, picks: list[dict]) -> list[dict]:
    """QA 결함을 개발 담당이 보고 정한다. picks: [{index, comment}] 고칠 결함(QA 결과의 결함 순서)과 의견.

    고른 결함이 있으면 A03이 그 결함과 의견만 받아 고친다 (→ G3 → A04 → A06을 다시 거친다).
    하나도 고르지 않으면 고치지 않고 G4(배포 승인)로 넘어간다. 저장한 picks를 돌려준다.
    """
    members.require_role(conn, run["project_id"], user_id, "developer")
    write_lock(conn)  # 두 번 눌러도 한 번만 정해지게
    run = get_run(conn, run["id"])
    if not qa_review_waiting(run):
        raise HTTPException(status_code=409, detail="QA 결함 확인을 기다리는 실행이 아닙니다.")
    qa = load_qa(run)
    if not qa or qa.get("sha") != run["tested_sha"] or qa.get("sha") != sha:
        raise HTTPException(status_code=409, detail="QA 결과가 바뀌었습니다. 화면을 새로 고친 뒤 다시 골라 주세요.")
    defects = qa.get("defects") or []
    indexes = [p["index"] for p in picks]
    if len(set(indexes)) != len(indexes) or any(not 0 <= i < len(defects) for i in indexes):
        raise HTTPException(status_code=400, detail="고른 결함이 QA 결과에 없습니다.")
    saved = [
        {"index": p["index"], "id": defects[p["index"]].get("id"), "name": defects[p["index"]].get("name"),
         "comment": (p.get("comment") or "").strip()[:MAX_QA_COMMENT]}
        for p in sorted(picks, key=lambda p: p["index"])
    ]
    insert(conn, "qa_reviews", run_id=run["id"], sha=sha, user_id=user_id, picks=saved)
    step = "A03" if saved else next_step(get_plan(conn, run["plan_id"]), "A06")
    update(conn, "runs", run["id"], status="running", waiting_input=None, current_step=step)
    return saved


def redeploy(conn, source: dict, user_id: int) -> tuple[int, int]:
    """검사를 통과한 실행의 같은 커밋을 다시 배포한다. 새 실행을 만들고 G4부터 진행한다."""
    members.require_role(conn, source["project_id"], user_id, "deployer")
    write_lock(conn)  # 두 번 눌러도 '진행 중인 실행' 검사와 새 실행 만들기가 겹치지 않게
    source = get_run(conn, source["id"])
    if not source["tested_sha"] or source["status"] != "done":
        raise HTTPException(status_code=409, detail="검사를 통과한 실행만 다시 배포할 수 있습니다.")
    if active_run(conn, source["project_id"]) is not None:
        raise HTTPException(status_code=409, detail="진행 중인 실행이 있어 다시 배포할 수 없습니다.")

    run_id = insert(
        conn, "runs",
        project_id=source["project_id"], plan_id=source["plan_id"], redeploy_of_run_id=source["id"],
        status="running", current_step="G4", candidate_sha=source["candidate_sha"], tested_sha=source["tested_sha"],
    )
    # 이전 실행의 배포 전 검사 결과를 그대로 옮긴다 (같은 커밋)
    rows = fetch_all(
        conn,
        "select * from test_results where run_id = ? and phase = 'pre' and sha = ?",
        (source["id"], source["tested_sha"]),
    )
    for r in rows:
        insert(conn, "test_results", run_id=run_id, ac_id=r["ac_id"], result=r["result"], sha=r["sha"], phase="pre", evidence_path=r["evidence_path"],
               reason=r["reason"])
    # 사람이 직접 확인한 기록도 옮긴다. 없으면 재배포 G4와 검사 화면에 그 조건이 그냥 "실패"로 보인다
    overrides = fetch_all(conn, "select * from test_overrides where run_id = ? and sha = ? order by id", (source["id"], source["tested_sha"]))
    for o in overrides:
        insert(conn, "test_overrides", run_id=run_id, ac_id=o["ac_id"], sha=o["sha"], user_id=o["user_id"],
               reason=o["reason"], created_at=o["created_at"])
    # QA 결과도 옮긴다. 없으면 재배포 G4와 배포 화면에 QA 결함과 이슈가 빠진다 (보고서 파일은 원래 자리를 가리킨다)
    qa = load_qa(source)
    if qa and qa.get("sha") == source["tested_sha"]:
        save_qa(get_run(conn, run_id), qa)
    # QA 결함을 개발 담당이 정한 기록도 옮긴다. 없으면 재배포 G4와 배포 화면에 '고치지 않기로 함'이 빠진다
    reviews = fetch_all(conn, "select * from qa_reviews where run_id = ? and sha = ? order by id", (source["id"], source["tested_sha"]))
    for q in reviews:
        insert(conn, "qa_reviews", run_id=run_id, sha=q["sha"], user_id=q["user_id"], picks=q["picks"], created_at=q["created_at"])

    _open_gate(conn, get_run(conn, run_id), "G4")
    req = approvals.pending(conn, source["project_id"], "G4", run_id)[0]
    return run_id, req["id"]
