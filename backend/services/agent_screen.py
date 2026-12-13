"""에이전트 화면(기획, 화면 설계, 개발, 테스트, 배포)에 돌려줄 모양을 만든다.

- waiting_on: 지금 사람을 기다리는 일 하나 (누구에게 Slack으로 언제 요청했는지)
- agent_view: A02~A05 화면의 대화와 산출물
"""

import re
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException

import config
from db import fetch_all, fetch_one, insert, write_lock
from services import approvals, artifacts, controller, members, notify, planning, publish
from workspace_server import gitops
from workspace_server.guards import workspace_dir

# 승인 지점 → 그 결정을 하는 에이전트 화면
GATE_SCREEN = {"G1": "A01", "G2": "A02", "G3": "A03", "G4": "A05"}
# 에이전트 화면 → 대화에 보일 승인 지점 (반려 의견 = 수정 요청)
CHAT_GATES = {"A02": ("G2",), "A03": ("G3", "G4"), "A04": (), "A06": (), "A05": ()}
MAX_LINES = 3000  # 화면에 보낼 코드 줄 수 상한


# ── 사람을 기다리는 일 ─────────────────────────────────────


def _asked(conn, project_id: int, run: dict | None) -> tuple[dict, tuple] | None:
    """(기다리는 일, 그 일로 보낸 Slack 알림을 찾을 조건). 기다리는 일이 없으면 None."""
    if approvals.pending(conn, project_id, "G1"):
        if planning.processing(conn, project_id):
            return None
        blockers = planning.confirm_blockers(conn, project_id)
        ask = {"kind": "G1", "agent": "A01", "role": "planner", "blocked": " ".join(blockers) or None}
        return ask, (("a01_done", "change_registered"), None, "")
    if run is None:
        return None

    if run["status"] == "waiting_approval":
        req = fetch_one(
            conn, "select * from approval_requests where run_id = ? and status = 'pending' order by id desc limit 1", (run["id"],),
        )
        if req is None:
            return None
        ask = {"kind": req["gate"], "agent": GATE_SCREEN[req["gate"]], "role": req["role"],
               "approval_id": req["id"], "target_hash": req["target_hash"],
               "blocked": approvals.deploy_target_problem(conn, req)}
        return ask, ((f"{req['gate'].lower()}_requested",), run["id"], req["created_at"])

    last_step = fetch_one(conn, "select created_at from run_steps where run_id = ? order by id desc limit 1", (run["id"],))
    since = last_step["created_at"] if last_step else ""
    if controller.qa_review_waiting(run):
        return {"kind": "qa_review", "agent": "A06", "role": "developer", "blocked": None}, (("qa_review",), run["id"], since)
    if run["status"] == "waiting_input" and run["waiting_input"]:
        return {"kind": "scope", "agent": "A02", "role": "designer", "blocked": None}, (("scope_waiting",), run["id"], since)
    if run["status"] == "failed" and run["failure"]:
        f = run["failure"]
        return {"kind": "failed", "agent": f["step"], "role": f["role"], "blocked": None}, (("failed",), run["id"], since)
    return None


def waiting_on(conn, project: dict, run: dict | None, roles: list[str]) -> dict | None:
    """지금 사람을 기다리는 일: {kind, agent, role, names, can_decide, blocked, slack, ...}"""
    found = _asked(conn, project["id"], run)
    if found is None:
        return None
    ask, where = found
    people = [m for m in members.list_members(conn, project["id"]) if ask["role"] in m["roles"]]
    rows = notify.sent_for(conn, project["id"], *where)
    sent = [r for r in rows if r["status"] == "sent"]
    slack = None
    if sent or (rows and config.NOTIFY_ENABLED):
        got = {r["recipient"] for r in (sent or rows)}
        slack = {
            "names": [m["name"] for m in people if m["slack_user_id"] in got],
            "status": "sent" if sent else rows[-1]["status"],
            "sent_at": sent[-1]["sent_at"] if sent else None,
        }
    return {**ask, "names": [m["name"] for m in people], "can_decide": ask["role"] in roles, "slack": slack}


def remind(conn, project: dict, run: dict | None) -> None:
    """기다리는 담당에게 같은 Slack 메시지를 한 번 더 보낸다."""
    write_lock(conn)  # 두 번 눌러도 한 번만 쌓이게
    found = _asked(conn, project["id"], run)
    rows = notify.sent_for(conn, project["id"], *found[1]) if found else []
    if not rows:
        raise HTTPException(status_code=409, detail="다시 알릴 Slack 메시지가 없습니다.")
    if not notify.send_again(conn, rows):
        raise HTTPException(status_code=409, detail="조금 전에 알렸습니다. 잠시 뒤에 다시 눌러 주세요.")


# ── 산출물 ─────────────────────────────────────────────────


def _features(conn, project_id: int) -> list[dict]:
    """확정된 기획서의 출시 기능과 완료 조건. 화면 설계부터 배포까지 같은 목록을 본다."""
    version = artifacts.latest(conn, project_id, "planning", "confirmed")
    if version is None:
        return []
    bundle = artifacts.planning_bundle(version)
    return [
        {"id": f["id"], "name": f["name"],
         "criteria": [{"id": c["id"], "condition": c["condition"], "required": bool(c.get("required")) and c.get("origin") != "미정"}
                      for c in bundle["criteria"] if c["feature_id"] == f["id"]]}
        for f in bundle["planning"].get("release_scope", {}).get("features", [])
        if f.get("included_in_release") is not False
    ]


def _figma_url(screen: dict, ref: dict | None) -> str | None:
    """그 화면의 프레임이 바로 열리는 Figma 주소"""
    url, node = screen["figma_url"], (ref or {}).get("node_id")
    if not url or not node or "node-id=" in url:
        return url
    return f"{url}{'&' if '?' in url else '?'}node-id={node.replace(':', '-')}"


def _screens(conn, project_id: int) -> dict:
    """화면 목록. changed는 바로 전 버전에서 달라진 화면."""
    version = artifacts.latest(conn, project_id, "screen_plan")
    if version is None:
        return {"version": None, "screens": []}

    def spec(v: dict) -> dict:
        return {s["screen_id"]: s for s in artifacts.read_json(v, "screen_plan.json").get("screens", [])}

    def same(a: dict | None, b: dict | None) -> bool:  # Figma 주소가 바뀐 것은 화면이 달라진 것이 아니다
        return {**(a or {}), "design_ref": None} == {**(b or {}), "design_ref": None}

    now_spec = spec(version)
    prev = artifacts.get_version(conn, version["prev_version_id"])
    prev_spec = spec(prev) if prev else now_spec
    return {
        "version": version["version"],
        "screens": [
            {"id": s["id"], "name": s["name"], "figma_url": _figma_url(s, now_spec.get(s["id"], {}).get("design_ref")),
             "features": now_spec.get(s["id"], {}).get("related_features", []),
             "changed": not same(now_spec.get(s["id"]), prev_spec.get(s["id"]))}
            for s in artifacts.read_json(version, "screens.json").get("screens", [])
        ],
    }


def figma_images(conn, project_id: int, scale: float = 1) -> dict[str, str]:
    """화면 그림 주소 {화면 ID: 주소}. FIGMA_TOKEN이 없으면 비어 있고, 화면은 Figma 미리보기를 대신 보인다.
    scale은 그림 배율 (브랜치에 올릴 그림은 2)."""
    version = artifacts.latest(conn, project_id, "screen_plan")
    if version is None or not config.FIGMA_TOKEN:
        return {}
    from integrations import figma

    nodes = {}  # 화면 ID → (파일 키, 프레임 ID)
    for s in artifacts.read_json(version, "screen_plan.json").get("screens", []):
        ref = s.get("design_ref") or {}
        key = re.search(r"figma\.com/(?:design|file)/(\w+)", ref.get("figma_url") or "")
        if key and ref.get("node_id"):
            nodes[s["screen_id"]] = (key[1], ref["node_id"])
    urls = {}
    for file_key in {k for k, _ in nodes.values()}:
        ids = [n for k, n in nodes.values() if k == file_key]
        urls |= {(file_key, n): u for n, u in figma.image_urls(file_key, ids, scale).items()}
    return {sid: urls[node] for sid, node in nodes.items() if node in urls}


def _code_range(conn, project_id: int) -> tuple[Path, str | None, str] | None:
    """(작업 공간, 이번 개발 전 커밋, 개발한 커밋). 아직 커밋이 없으면 None."""
    run = fetch_one(
        conn, "select candidate_sha from runs where project_id = ? and candidate_sha is not null order by id desc limit 1", (project_id,),
    )
    root = workspace_dir(project_id)
    if run is None or not (root / ".git").exists():
        return None
    version = artifacts.latest(conn, project_id, "tech_spec")
    base = artifacts.read_json(version, "tech_spec.json").get("base_sha") if version else None
    return root, base, run["candidate_sha"]


@lru_cache(maxsize=128)
def _tree(root: Path, base: str | None, sha: str) -> list[dict]:
    """커밋의 파일 목록. changed는 이번 개발에서 바뀐 파일 (처음 만든 버전이면 모두 False)."""
    names = gitops.git(root, "-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", sha).splitlines()
    changed = set()
    if base:
        changed = set(gitops.git(root, "-c", "core.quotepath=false", "diff", "--name-only", base, sha).splitlines())
    return [{"path": n, "changed": n in changed} for n in names]


def code_files(conn, project_id: int) -> list[dict]:
    where = _code_range(conn, project_id)
    if where:
        try:
            return _tree(*where)
        except RuntimeError:
            pass  # 임시 에이전트는 실제 커밋을 만들지 않는다 → 계획한 파일 이름만 보인다
    version = artifacts.latest(conn, project_id, "tech_spec")
    paths = artifacts.read_json(version, "tech_spec.json").get("planned_paths", []) if version else []
    return [{"path": p, "changed": False} for p in paths]


def code_lines(conn, project_id: int, path: str) -> dict:
    """파일 하나의 내용: {lines: [{kind: "" | add | del, no, text}], truncated}"""
    missing = HTTPException(status_code=404, detail="볼 수 있는 파일이 아닙니다.")
    where = _code_range(conn, project_id)
    if where is None:
        raise missing
    root, base, sha = where
    try:
        file = next((f for f in _tree(*where) if f["path"] == path), None)
        if file is None:
            raise missing
        if file["changed"]:
            out = gitops.git(root, "diff", "--unified=100000", base, sha, "--", f":(literal){path}").splitlines()
            start = next((i for i, line in enumerate(out) if line.startswith("@@")), len(out))
            raw = [line for line in out[start + 1:] if not line.startswith("\\")]
        else:
            raw = [" " + line for line in gitops.git(root, "show", f"{sha}:{path}").splitlines()]
    except RuntimeError:
        raise missing from None
    if any("\0" in line for line in raw):
        raw = []  # 그림 같은 이진 파일

    lines, old, new = [], 0, 0
    for line in raw[:MAX_LINES]:
        kind = {"+": "add", "-": "del"}.get(line[:1], "")
        old += kind != "add"
        new += kind != "del"
        lines.append({"kind": kind, "no": old if kind == "del" else new, "text": line[1:]})
    return {"lines": lines, "truncated": len(raw) > MAX_LINES}


def _rounds(conn, run: dict | None, phase: str = "pre") -> list[dict]:
    """검사 회차마다의 결과 (같은 커밋이 한 회차): [{sha, results: {완료 조건 ID: pass|fail|not_run}, reasons: {ID: 실패·미실행 이유}}]"""
    if run is None:
        return []
    rounds: dict[str, dict] = {}
    for r in fetch_all(conn, "select ac_id, result, sha, reason from test_results where run_id = ? and phase = ? order by id",
                       (run["id"], phase)):
        one = rounds.setdefault(r["sha"], {"sha": r["sha"], "results": {}, "reasons": {}, "confirmed": {}})
        one["results"][r["ac_id"]] = r["result"]
        if r["reason"]:
            one["reasons"][r["ac_id"]] = r["reason"]
    if phase == "pre":
        # 사람이 직접 확인하고 통과로 본 조건 (검사 결과는 실패·미실행 그대로)
        rows = fetch_all(
            conn,
            "select o.ac_id, o.sha, o.reason, u.name from test_overrides o join users u on u.id = o.user_id where o.run_id = ? order by o.id",
            (run["id"],),
        )
        for o in rows:
            if o["sha"] in rounds and rounds[o["sha"]]["results"].get(o["ac_id"]) in ("fail", "not_run"):
                rounds[o["sha"]]["confirmed"][o["ac_id"]] = {"by": o["name"], "reason": o["reason"]}
    return list(rounds.values())


# ── 화면 ───────────────────────────────────────────────────


def _messages(conn, project_id: int, agent: str) -> list[dict]:
    """에이전트의 단계 기록, 사람의 승인 의견, 화면에서 나눈 말을 시간순으로 합친다."""
    out = [
        {"id": f"s{s['id']}", "sender": "agent", "author": None, "failed": s["status"] == "failed",
         "body": s["summary"] + (f"\n{s['error']}" if s["error"] and s["error"] != s["summary"] else ""), "created_at": s["created_at"]}
        for s in fetch_all(conn, "select * from run_steps where project_id = ? and agent = ? order by id", (project_id, agent))
    ]
    gates = CHAT_GATES[agent]
    marks = ", ".join("?" for _ in gates)
    rows = fetch_all(
        conn,
        f"""
        select a.id, a.decision, a.comment, a.created_at, u.name as author, r.gate
        from approval_requests r
        join approvals a on a.request_id = r.id
        join users u on u.id = a.approver_id
        where r.project_id = ? and r.gate in ({marks})
        """,
        (project_id, *gates),
    )
    out += [
        {"id": f"d{r['id']}", "sender": "user", "author": r["author"], "failed": False,
         "body": r["comment"] or "승인", "created_at": r["created_at"]}
        for r in rows if r["decision"] == "reject" or r["gate"] != "G4"  # G4 승인은 배포 화면의 일이다
    ]
    out += [
        {"id": f"m{m['id']}", "sender": "user" if m["user_id"] else "agent", "author": m["author"], "failed": False,
         "body": m["body"], "created_at": m["created_at"]}
        for m in fetch_all(
            conn,
            "select m.*, u.name as author from agent_messages m left join users u on u.id = m.user_id "
            "where m.project_id = ? and m.agent = ? order by m.id",
            (project_id, agent),
        )
    ]
    return sorted(out, key=lambda m: m["created_at"])


def agent_view(conn, project: dict, run: dict | None, agent: str) -> dict:
    """GET /api/projects/{pid}/agents/{agent}"""
    pid = project["id"]
    out = {"messages": _messages(conn, pid, agent), "features": _features(conn, pid)}
    if agent == "A02":
        out |= _screens(conn, pid)
        out["scope"] = run["waiting_input"] if run and run["status"] == "waiting_input" and run["current_step"] == "A02_scope" else None
    elif agent == "A03":
        version = artifacts.latest(conn, pid, "tech_spec")
        spec = artifacts.read_json(version, "tech_spec.json") if version else {}
        out["files"] = code_files(conn, pid)
        out["spec"] = {k: spec.get(k) for k in ("architecture", "components", "apis", "data_entities")} if version else None
        reqs = approvals.pending(conn, pid, "G3", run["id"]) if run else []
        out["out_of_plan"] = (reqs[0]["detail"] or {}).get("changes", []) if reqs else []
        out["out_of_plan_kind"] = (reqs[0]["detail"] or {}).get("kind", "changed") if reqs else None
        # 코드는 화면에 싣지 않고, A03의 브랜치가 올라간 GitHub 주소를 준다 (커밋이 생긴 뒤부터)
        out["repository_url"] = publish.branch_url(project, "A03") if run and run["candidate_sha"] else None
    elif agent == "A04":
        out["rounds"] = _rounds(conn, run)
        out["ready"] = controller.ready_to_confirm(conn, run)  # 검사 결과 확정 버튼을 켤지
    elif agent == "A06":
        out["qa"] = _qa(run)
        out["review"] = _qa_review(conn, run)
    else:
        out |= _deploy(conn, run)
    return out


def _deploy(conn, run: dict | None) -> dict:
    """배포 화면: 배포할(배포한) 대상, 검사 결과, 승인한 사람, Slack으로 알린 곳."""
    if run is None:
        return {"target": None, "sha": None, "results": {}, "confirmed": {}, "check": None, "post": {}, "approval": None, "notified": [], "qa": None}
    pre, post = _rounds(conn, run), _rounds(conn, run, "post")
    approval = fetch_one(
        conn,
        "select u.name, a.created_at from approval_requests r join approvals a on a.request_id = r.id "
        "join users u on u.id = a.approver_id where r.run_id = ? and r.gate = 'G4' and a.decision = 'approve' order by a.id desc limit 1",
        (run["id"],),
    )
    rows = notify.sent_for(conn, run["project_id"], ("deployed",), run["id"], "")
    names = {m["slack_user_id"]: m["name"] for m in members.list_members(conn, run["project_id"]) if m["slack_user_id"]}
    return {
        "target": controller.get_plan(conn, run["plan_id"])["target"],
        "sha": run["pushed_sha"] or run["tested_sha"],
        "results": pre[-1]["results"] if pre else {},
        "confirmed": pre[-1]["confirmed"] if pre else {},  # 실패했지만 사람이 직접 확인한 조건
        "check": run["deploy_check"],  # A05의 배포 확인 (첫 화면 응답, 떠 있는 커밋)
        "post": post[-1]["results"] if post else {},  # 예전 실행의 배포 후 검사 결과 (지금은 A05가 확인한다)
        "approval": approval,
        "notified": [names.get(r["recipient"], "프로젝트 채널") for r in rows if r["status"] == "sent"],
        "qa": _qa(run),  # 배포 담당이 G4에서 볼 QA 결과
        "qa_review": _qa_review(conn, run),  # 결함을 고치지 않기로 했으면 누가 언제 정했는지
    }


def _qa(run: dict | None) -> dict | None:
    """마지막 QA 결과. 서버 안의 보고서 경로는 내보내지 않고, 내려받을 주소만 준다."""
    qa = controller.load_qa(run) if run else None
    if qa is None:
        return None
    report = f"/api/projects/{run['project_id']}/runs/{run['id']}/qa/report" if qa.get("report_path") else None
    return {**{k: v for k, v in qa.items() if k != "report_path"}, "report_url": report}


def _qa_review(conn, run: dict | None) -> dict | None:
    """지금 QA 결과에 대해 개발 담당이 마지막으로 정한 것: {by, at, picks}. 아직 정하지 않았으면 None."""
    qa = controller.load_qa(run) if run else None
    if qa is None or qa.get("sha") != run["tested_sha"]:
        return None
    review = controller.last_qa_review(conn, run)
    return {"by": review["name"], "at": review["created_at"], "picks": review["picks"]} if review else None


# ── 화면에서 하는 말 ───────────────────────────────────────


def say(conn, project_id: int, run_id: int, agent: str, user_id: int | None, body: str) -> None:
    insert(conn, "agent_messages", project_id=project_id, run_id=run_id, agent=agent, user_id=user_id, body=body)


def test_report(conn, project: dict, run: dict) -> dict:
    """A04가 질문에 답할 때 보는 것: 완료 조건, 회차별 결과, 마지막 검사 기록, 지금까지 나눈 말."""
    rounds = _rounds(conn, run)
    if not rounds:
        raise HTTPException(status_code=409, detail="아직 검사 결과가 없습니다.")
    row = fetch_one(
        conn,
        "select evidence_path from test_results where run_id = ? and phase = 'pre' and evidence_path is not null order by id desc limit 1",
        (run["id"],),
    )
    path = Path(row["evidence_path"]) if row else None
    return {
        "features": _features(conn, project["id"]),
        "rounds": rounds,
        "evidence": path.read_text(encoding="utf-8")[:60_000] if path and path.is_file() else "",
        # 최근 12개, 하나당 HISTORY_CHARS자까지 (긴 답변이나 예전 글이 질문마다 비용을 늘리지 않게)
        "history": [f"{m['author'] or 'A04'}: {_clip(m['body'])}" for m in _messages(conn, project["id"], "A04")][-12:],
    }


HISTORY_CHARS = 500


def _clip(text: str) -> str:
    return text if len(text) <= HISTORY_CHARS else text[:HISTORY_CHARS] + "…(생략)"
