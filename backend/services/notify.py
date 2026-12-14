"""단계 알림(Slack)과 문서 게시(Notion) (02 4.6·4.7, 04 7.4·7.5).

두 부분으로 나뉜다.
1. 쌓기: 이벤트가 생긴 그 DB 트랜잭션 안에서 notifications에 "보낼 것"(pending)을 쌓는다.
   - 이벤트와 같은 트랜잭션이라, 승인은 저장됐는데 알림만 빠지거나 그 반대가 되는 일이 없다.
   - 바로 보내지 않으므로 Slack이 느리거나 죽어 있어도 실행은 멈추지 않는다 (04 7.5).
2. 보내기: 백그라운드 작업자(main.py)가 몇 초마다 send_pending()을 불러 실제로 보낸다.
   실패하면 기록하고 간격을 두고 다시 보낸다.

Notion도 같은 표(notifications, channel='notion')에 쌓는다. 받는 곳(recipient) 칸에는 문서 종류
(planning, tech_spec, checks, deploy)를 적고, payload에 게시할 마크다운 전체를 담는다.

규칙 (02 4.7)
- 메시지는 이 파일의 함수가 정해진 형식으로 만든다. LLM이 직접 보내지 않는다.
- 요구사항 원문, 코드, 자격 증명은 넣지 않는다. 요약과 링크만 보낸다.
- 승인의 기준은 서버의 승인 기록이다. Slack 메시지는 알림 용도로만 쓴다.
"""

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

import config
from db import fetch_all, fetch_one, get_connection, insert, now, update
from services import artifacts, members, notion_docs, releases

log = logging.getLogger(__name__)

# 승인 지점 → (부탁하는 말, 링크 글자, 열리는 에이전트 화면)
GATE_ASK = {
    "G2": ("화면을 승인해 주세요", "화면 확인하기", "A02"),
    "G3": ("작업 계획 밖 파일을 확인해 주세요", "개발 화면 열기", "A03"),
    "G4": ("배포를 승인해 주세요", "배포 내용 확인하기", "A05"),
}
AGENT_NAME = {"A01": "기획", "A02": "화면 설계", "A03": "개발", "A04": "테스트", "A06": "QA", "A05": "배포"}


# ── 쌓기 ───────────────────────────────────────────────────


def slack_ids(conn, project_id: int, roles: tuple[str, ...]) -> list[str]:
    """이 역할 중 하나라도 가진 멤버의 Slack 사용자 ID. 한 사람이 여러 역할이어도 한 번만."""
    ids = []
    for m in members.list_members(conn, project_id):
        if m["slack_user_id"] and set(m["roles"]) & set(roles) and m["slack_user_id"] not in ids:
            ids.append(m["slack_user_id"])
    return ids


def enqueue(conn, project_id: int, event: str, key: str, text: str, *,
            run_id: int | None = None, roles: tuple[str, ...] = (), to_channel: bool = False, user_ids: tuple[int, ...] = ()) -> int:
    """알림을 쌓는다. 쌓은 수를 돌려준다.

    key       : 이 이벤트를 구분하는 값. 받는 사람마다 뒤에 ID를 붙여 dedupe_key가 된다.
                같은 dedupe_key는 한 번만 쌓인다 (서버를 다시 켜서 같은 단계를 또 지나가도 두 번 안 간다)
    roles     : 이 역할을 가진 멤버 모두에게 개인 메시지 (Slack ID가 있는 멤버만)
    to_channel: 프로젝트 알림 채널(SLACK_CHANNEL_ID)에도 보낼지
    user_ids  : 역할과 상관없이 이 사용자들에게 개인 메시지 (Slack ID가 있는 사람만)
    """
    recipients = slack_ids(conn, project_id, roles)
    for uid in user_ids:
        row = fetch_one(conn, "select slack_user_id from users where id = ?", (uid,))
        if row and row["slack_user_id"] and row["slack_user_id"] not in recipients:
            recipients.append(row["slack_user_id"])
    if to_channel and config.SLACK_CHANNEL_ID:
        recipients.append(config.SLACK_CHANNEL_ID)

    count = 0
    for recipient in recipients:
        try:
            insert(
                conn, "notifications",
                project_id=project_id, run_id=run_id, channel="slack", event=event, recipient=recipient,
                dedupe_key=f"{key}-{recipient}", status="pending", payload={"text": text}, next_try_at=now(),
            )
            count += 1
        except sqlite3.IntegrityError:
            pass  # 이미 쌓은 알림
    return count


def publish(conn, project_id: int, event: str, key: str, kind: str, markdown: str, *,
            run_id: int | None = None, version_id: int | None = None, extra: dict | None = None) -> int:
    """Notion 문서 게시를 쌓는다. NOTION_TOKEN과 NOTION_PARENT_PAGE가 없으면 쌓지 않는다.

    kind      : 문서 종류. 프로젝트마다 종류별로 페이지 하나를 두고 내용을 바꿔 간다
    version_id: 기획서처럼 산출물 버전이 있으면, 게시한 페이지 주소를 그 버전의 external_url에 적는다
    """
    if not config.notion_on():
        return 0
    payload = {"kind": kind, "markdown": markdown, "version_id": version_id, **(extra or {})}
    try:
        insert(
            conn, "notifications",
            project_id=project_id, run_id=run_id, channel="notion", event=event, recipient=kind,
            dedupe_key=f"{key}-notion", status="pending", payload=payload, next_try_at=now(),
        )
        return 1
    except sqlite3.IntegrityError:
        return 0  # 이미 쌓은 게시


def sent_for(conn, project_id: int, events: tuple[str, ...], run_id: int | None, since: str) -> list[dict]:
    """이 일로 쌓은 Slack 알림 (since 이후). 화면에 누구에게 언제 보냈는지 보일 때 쓴다."""
    marks = ", ".join("?" for _ in events)
    return fetch_all(
        conn,
        f"select * from notifications where project_id = ? and channel = 'slack' and event in ({marks}) "
        "and run_id is ? and created_at >= ? order by id",
        (project_id, *events, run_id, since),
    )


def send_again(conn, rows: list[dict]) -> int:
    """이미 쌓은 알림을 같은 사람에게 한 번 더 보낸다. 1분 안에는 다시 쌓지 않는다."""
    last = rows[-1]
    if last["created_at"] > (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(timespec="milliseconds"):
        return 0
    latest = {r["recipient"]: r for r in rows}  # 받는 사람마다 마지막 것
    for recipient, r in latest.items():
        insert(
            conn, "notifications",
            project_id=r["project_id"], run_id=r["run_id"], channel="slack", event=r["event"], recipient=recipient,
            dedupe_key=f"again{last['id']}-{recipient}", status="pending", payload=r["payload"], next_try_at=now(),
        )
    return len(latest)


def link(path: str) -> str:
    """화면 주소. 예) link("/approvals/3") → http://localhost:5173/approvals/3"""
    return config.APP_URL.rstrip("/") + path


def agent_page(project_id: int, agent: str) -> str:
    """에이전트 화면 주소. 예) http://localhost:5173/projects/3/agents/A02"""
    return link(f"/projects/{project_id}/agents/{agent}")


def _esc(text) -> str:
    """사용자·에이전트가 쓴 글을 Slack에 그대로 보이게 한다 (Slack 문서의 이스케이프: & < >).

    바꾸지 않으면 <!channel>(채널 전체 호출), <@U…>(사람 호출), <주소|글자>(글자만 보이는 링크)로 읽힌다.
    Orbit이 slack_link로 만든 링크에는 쓰지 않는다 (링크가 깨진다).
    """
    return str(text if text is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def slack_link(url: str, label: str) -> str:
    """Slack에서 글자를 누르면 열리는 링크. 글자 쪽은 | > 로 링크를 깨지 못하게 바꾼다"""
    return f"<{url}|{_esc(label).replace('|', '¦')}>"


def run_page(project: dict) -> str:
    """프로젝트의 실행 상태 화면 주소."""
    return link("/projects/" + str(project["id"]))


def _project(conn, project_id: int) -> dict:
    return fetch_one(conn, "select * from projects where id = ?", (project_id,))


def _criteria(conn, project_id: int) -> dict[str, dict]:
    """확정된 기획서의 완료 조건 {id: 조건}. 검사 결과에 조건 문장을 붙일 때 쓴다."""
    version = artifacts.latest(conn, project_id, "planning", "confirmed")
    if version is None:
        return {}
    return {c["id"]: c for c in artifacts.planning_bundle(version)["criteria"]}


def _short(text: str | None, limit: int = 200) -> str:
    """요약이나 실패 이유를 짧게. 긴 로그가 통째로 가지 않게 한다."""
    text = (text or "").strip().replace("\n", " ")
    text = text if len(text) <= limit else text[: limit - 1] + "…"
    return _esc(text)  # 자른 뒤에 바꾼다 (&lt; 같은 것이 중간에 잘리지 않게)


# ── 이벤트별 메시지 (02 4.7 표) ────────────────────────────


def a01_done(conn, project_id: int, version: dict, bundle: dict, open_questions: int, g1_request: dict) -> None:
    """A01 기획 초안 완료 → 기획 담당 (첫 초안만) + Notion 기획서."""
    p = _project(conn, project_id)
    features = bundle["planning"].get("release_scope", {}).get("features", [])
    page = agent_page(project_id, "A01")
    text = (
        f"[{_esc(p['name'])}] 기획서를 확인하고 확정해 주세요\n"
        f"기능 {len(features)}개와 완료 조건 {len(bundle['criteria'])}개를 정리했습니다."
        + (f" 답할 질문이 {open_questions}개 있습니다." if open_questions else "") + "\n"
        + slack_link(page, "기획서 확인하기")
    )
    if version["version"] == 1:  # 채팅으로 고칠 때마다 새 버전이 나오므로 첫 초안만 알린다
        enqueue(conn, project_id, "a01_done", f"p{project_id}-g1-{g1_request['id']}", text, roles=("planner",))
    publish(conn, project_id, "a01_done", f"p{project_id}-planning-v{version['version']}-draft", "planning",
            notion_docs.planning(version, bundle, page), version_id=version["id"])


def planning_confirmed(conn, project_id: int, version: dict) -> None:
    """G1 확정 → Notion 기획서 페이지를 "확정 vN"으로 (변경 요청을 다시 확정할 때도 여기로 온다)."""
    version = artifacts.get_version(conn, version["id"])  # 확정으로 바뀐 상태를 다시 읽는다
    page = agent_page(project_id, "A01")
    publish(conn, project_id, "g1_confirmed", f"p{project_id}-planning-v{version['version']}-confirmed", "planning",
            notion_docs.planning(version, artifacts.planning_bundle(version), page), version_id=version["id"])


def scope_waiting(conn, run: dict, waiting: dict) -> None:
    """A02가 Figma 작업 범위 확인을 기다림 → 디자인 담당."""
    p = _project(conn, run["project_id"])
    text = (
        f"[{_esc(p['name'])}] Figma에 그릴 화면을 확인해 주세요\n"
        f"화면 {len(waiting.get('frames', []))}개를 그리려고 합니다.\n"
        + slack_link(agent_page(p["id"], "A02"), "그릴 화면 확인하기")
    )
    enqueue(conn, p["id"], "scope_waiting", f"run{run['id']}-scope", text, run_id=run["id"], roles=("designer",))


def qa_review(conn, run: dict, count: int) -> None:
    """A06 QA에서 결함이 나와 확인을 기다림 → 개발 담당 (고칠 결함을 골라 개발로 보내거나 배포 승인으로 넘긴다)."""
    p = _project(conn, run["project_id"])
    n = fetch_one(conn, "select count(*) as n from run_steps where run_id = ?", (run["id"],))["n"]
    text = (
        f"[{_esc(p['name'])}] QA 결함을 확인해 주세요\n"
        f"QA에서 결함 {count}건을 찾았습니다. 고칠 결함을 골라 개발로 보내거나, 고치지 않고 배포 승인으로 넘겨 주세요.\n"
        + slack_link(agent_page(p["id"], "A06"), "QA 결함 확인하기")
    )
    enqueue(conn, p["id"], "qa_review", f"run{run['id']}-qa-review-{n}", text, run_id=run["id"], roles=("developer",))


def a03_done(conn, run: dict, out: dict) -> None:
    """A03 개발 완료 → Notion 기술 명세 페이지 (Slack은 보내지 않는다)."""
    p = _project(conn, run["project_id"])
    sha = (out.get("candidate_sha") or "")[:12]
    ts = artifacts.latest(conn, p["id"], "tech_spec")
    if ts is not None:
        publish(conn, p["id"], "a03_done", f"run{run['id']}-tech-{sha}", "tech_spec",
                notion_docs.tech_spec(ts, out.get("tech_spec") or {}, sha, run_page(p)), run_id=run["id"])


def checks_ready(conn, run: dict, sha: str, results: list[dict]) -> None:
    """A04 배포 전 검사가 끝나 G4를 기다림 → Notion 검사 결과 페이지."""
    p = _project(conn, run["project_id"])
    publish(conn, p["id"], "checks", f"run{run['id']}-checks-{sha}", "checks",
            notion_docs.checks(sha, results, _criteria(conn, p["id"]), run_page(p)), run_id=run["id"])


def gate_opened(conn, run: dict, gate: str, req: dict, summary: str) -> None:
    """G2·G3·G4 승인 요청 → 그 승인 지점의 담당."""
    p = _project(conn, run["project_id"])
    roles = (members.GATE_ROLE[gate],)
    title, label, agent = GATE_ASK[gate]
    text = f"[{_esc(p['name'])}] {title}\n{_esc(summary)}\n{slack_link(agent_page(p['id'], agent), label)}"
    enqueue(conn, p["id"], f"{gate.lower()}_requested", f"run{run['id']}-{gate}-{req['id']}", text,
            run_id=run["id"], roles=roles)


def rejected(conn, run: dict, req: dict, comment: str | None) -> None:
    """G3·G4 반려 → 개발 담당 (A03부터 다시 한다)."""
    p = _project(conn, run["project_id"])
    text = (
        f"[{_esc(p['name'])}] {'배포가' if req['gate'] == 'G4' else '코드 변경이'} 반려되어 코드를 다시 고칩니다\n"
        f"의견: {_short(comment)}\n"
        + slack_link(agent_page(p["id"], "A03"), "개발 화면 열기")
    )
    enqueue(conn, p["id"], "rejected", f"run{run['id']}-reject-{req['id']}", text, run_id=run["id"], roles=("developer",))


def failed(conn, run: dict, failure: dict) -> None:
    """실패, 반복 한도 초과 → 그 단계의 담당 역할 (멈춘 단계, 이유, 다음에 할 일)."""
    p = _project(conn, run["project_id"])
    n = fetch_one(conn, "select count(*) as n from run_steps where run_id = ?", (run["id"],))["n"]
    text = (
        f"[{_esc(p['name'])}] {AGENT_NAME.get(failure['step'], failure['step'])} 단계가 멈췄습니다\n"
        f"이유: {_short(failure['reason'], 100)}\n"
        + slack_link(agent_page(p["id"], failure["step"]), "확인하고 다시 시도하기")
    )
    enqueue(conn, p["id"], "failed", f"run{run['id']}-fail-{n}", text, run_id=run["id"], roles=(failure["role"],))


def deployed(conn, run: dict, check: str) -> None:
    """A05 배포와 배포 확인 완료 → 배포 담당, 프로젝트 채널. check: 배포 확인 결과 한 줄."""
    p = _project(conn, run["project_id"])
    text = (
        f"[{_esc(p['name'])}] 배포가 끝났습니다\n"
        f"{_esc(run['deployment_url'])}에서 쓸 수 있습니다. 배포 확인: {_short(check)}\n"
        + slack_link(agent_page(p["id"], "A05"), "배포 결과 보기")
    )
    enqueue(conn, p["id"], "deployed", f"run{run['id']}-done", text, run_id=run["id"],
            roles=("deployer",), to_channel=True)
    record = link("/projects/" + str(p["id"]) + "/runs/" + str(run["id"]))
    publish(conn, p["id"], "deployed", f"run{run['id']}-deploy", "deploy",
            notion_docs.deploy(run, check, record), run_id=run["id"])


def release(conn, run: dict, rel: dict) -> None:
    """배포 기록 → Notion "배포 이력" 아래에 배포마다 하위 페이지 (그때의 기획서·API 명세서·QA 보고서 PDF를 붙인다)."""
    p = _project(conn, run["project_id"])
    record = link("/projects/" + str(p["id"]) + "/runs/" + str(run["id"]))
    title = f"배포 v{rel['number']} · {releases.day(rel['created_at'])}"
    publish(conn, p["id"], "deployed", f"run{run['id']}-release", f"release{rel['number']}",
            notion_docs.release(rel, record, releases.github_url(p, rel["number"])), run_id=run["id"],
            extra={"title": title, "files": rel["files"] or {}})


PR_STATUS = {"opened": "새로 엶", "already": "이미 열려 있음"}
PR_MERGE = {"merged": "main에 병합함", "already": "다른 PR로 함께 병합됨", "failed": "병합하지 못함, 확인 필요"}


def pull_requests(conn, run: dict, prs: list[dict]) -> None:
    """배포 뒤 연 PR(자동 병합했으면 그 결과까지) → 배포 담당, 개발 담당, 프로젝트 채널. 열린 PR이 없으면 보내지 않는다."""
    opened = [pr for pr in prs if pr.get("url")]
    if not opened:
        return
    p = _project(conn, run["project_id"])
    merging = any("merge" in pr for pr in opened)  # 자동 병합(ORBIT_AUTO_MERGE_PRS)을 했는지
    lines = [
        f"- {slack_link(pr['url'], pr['branch'])} "
        f"({PR_MERGE.get(pr.get('merge'), '열어 둠') if merging else PR_STATUS.get(pr['status'], pr['status'])})"
        for pr in opened
    ]
    failed = [pr["branch"] for pr in prs if pr["status"] == "failed"]
    if merging and all(pr.get("merge") in ("merged", "already") for pr in opened):
        head = f"배포한 브랜치의 PR {len(opened)}건을 열고 main에 병합했습니다."
    elif merging:
        head = f"배포한 브랜치의 PR {len(opened)}건을 열었습니다. 병합하지 못한 PR을 확인해 주세요."
    else:
        head = f"배포한 브랜치의 PR {len(opened)}건을 열었습니다. 검토한 뒤 병합해 주세요."
    text = (
        f"[{_esc(p['name'])}] {head}\n" + "\n".join(lines)
        + (f"\nPR을 열지 못한 브랜치: {_esc(', '.join(failed))}" if failed else "")
    )
    enqueue(conn, p["id"], "pull_requests", f"run{run['id']}-prs", text, run_id=run["id"],
            roles=("deployer", "developer"), to_channel=True)


def _roles_line(conn, project_id: int, user_id: int) -> str:
    roles = members.roles_of(conn, project_id, user_id)
    return "맡은 역할: " + (", ".join(members.role_label(r) for r in roles) if roles else "아직 없음")


def _github_line(project: dict, invite: dict | None) -> str:
    """GitHub 협력자 초대를 보냈으면 수락 안내 한 줄 (초대 메일은 GitHub이 따로 보낸다)."""
    if not invite:
        return ""
    return (f"\nGitHub 저장소 {_esc(project['repository'])}에 협력자로 초대했습니다. "
            f"7일 안에 수락해 주세요: {_esc(invite['url'])}")


def project_created(conn, project: dict, creator: dict, invite: dict | None = None) -> None:
    """프로젝트를 만듦 → GitHub 초대를 받은 경우에만 만든 사람에게 Slack 개인 메시지.

    저장소는 토큰 주인 계정에 생기므로, 다른 사람이 만들면 만든 사람도 협력자 초대(invite)를 받는다.
    """
    if not invite:
        return
    repo = f"\nGitHub 저장소: https://github.com/{_esc(project['repository'])}" if project.get("repository") else ""
    text = (
        f"[{_esc(project['name'])}] 프로젝트를 만들었습니다.\n"
        f"{_roles_line(conn, project['id'], creator['id'])}{repo}\n"
        f"요구사항 명세서를 올리면 기획이 시작됩니다: {agent_page(project['id'], 'A01')}"
        f"{_github_line(project, invite)}"
    )
    enqueue(conn, project["id"], "project_created", f"p{project['id']}-created", text, user_ids=(creator["id"],))


def member_joined(conn, project: dict, user: dict, by: dict, invite: dict | None = None) -> None:
    """프로젝트 멤버로 초대됨 → 그 사람에게 Slack 개인 메시지. GitHub 협력자 초대도 했으면 한 메시지에 같이 쓴다."""
    text = (
        f"[{_esc(project['name'])}] 프로젝트에 초대됐습니다 (초대한 사람: {_esc(by['name'])}).\n"
        f"{_roles_line(conn, project['id'], user['id'])}\n"
        f"프로젝트 보기: {run_page(project)}"
        f"{_github_line(project, invite)}"
    )
    enqueue(conn, project["id"], "member_joined", f"p{project['id']}-joined-{user['id']}", text, user_ids=(user["id"],))


def change_registered(conn, cr: dict) -> None:
    """변경 요청 분석 끝 → 다시 승인해야 하는 담당 역할 (바뀐 기능, 영향받는 단계, 재승인 링크)."""
    p = _project(conn, cr["project_id"])
    changed = cr["changed_ids"] or {}
    ids = changed.get("added", []) + changed.get("modified", []) + changed.get("removed", [])
    features = sorted({i for i in ids if i.startswith("FEAT-")})
    steps = (cr["impact"] or {}).get("rerun_steps", [])
    roles = tuple(dict.fromkeys(members.GATE_ROLE[g] for g in (cr["reapproval_gates"] or [])))
    text = (
        f"[{_esc(p['name'])}] 변경 요청이 등록되었습니다.\n"
        f"바뀐 항목 {len(ids)}개 (기능: {', '.join(features) or '없음'})\n"
        f"다시 실행할 단계: {', '.join(steps) or '없음'}, 다시 승인할 지점: {', '.join(cr['reapproval_gates'] or [])}\n"
        f"변경 내용: {link('/projects/' + str(p['id']) + '/changes/' + str(cr['id']))}"
    )
    enqueue(conn, p["id"], "change_registered", f"cr{cr['id']}", text, roles=roles)


# ── 보내기 ─────────────────────────────────────────────────


def _scrub(message: str) -> str:
    """오류 메시지에 토큰이 섞여 들어와도 DB에 남지 않게 지운다."""
    for token in (config.SLACK_BOT_TOKEN, config.NOTION_TOKEN):
        if token:
            message = message.replace(token, "***")
    return message[:500]


def _publish_notion(row: dict, notion) -> None:
    """Notion 게시 한 건. 처음이면 프로젝트 페이지와 문서 페이지를 만들고, 그다음부터는 내용만 바꾼다.

    만든 페이지 ID는 바로 notion_pages에 저장한다. 내용 바꾸기가 실패해 다시 시도해도 페이지가 두 개 생기지 않는다.
    """
    kind, pid = row["payload"]["kind"], row["project_id"]

    def page_of(kind: str) -> dict | None:
        with get_connection() as conn:
            return fetch_one(conn, "select * from notion_pages where project_id = ? and kind = ?", (pid, kind))

    def make(kind: str, parent_id: str, title: str, intro: str | None = None) -> dict:
        made = notion.create_page(parent_id, title, intro, notion_docs.ICONS.get(kind))
        with get_connection() as conn:
            insert(conn, "notion_pages", project_id=pid, kind=kind, page_id=made["id"], url=made.get("url"))
        return page_of(kind)

    project = page_of("project")
    if project is None:
        with get_connection() as conn:
            name = _project(conn, pid)["name"]
        project = make("project", notion.page_id_of(config.NOTION_PARENT_PAGE), name, notion_docs.NOTICE)
    if kind.startswith("release") and kind[len("release"):].isdigit():
        # 배포 기록: "배포 이력" 페이지(내용을 바꾸지 않는다) 아래에 배포마다 하위 페이지. 배포 순간의 PDF 사본을 붙인다
        history = page_of("releases") or make("releases", project["page_id"], notion_docs.TITLES["releases"], notion_docs.RELEASES_INTRO)
        page = page_of(kind) or make(kind, history["page_id"], row["payload"].get("title") or kind)
        pdfs = [(name, config.DATA_DIR / rel) for name, rel in (row["payload"].get("files") or {}).items()]
    else:
        page = page_of(kind) or make(kind, project["page_id"], notion_docs.TITLES.get(kind, kind))
        # 페이지 내용을 통째로 바꾼 뒤 붙이므로 늘 최신 PDF 하나만 남는다
        pdfs = [{
            "planning": ("기획서.pdf", artifacts.planning_pdf(pid)),  # A01. 지금 기획서로 만든 것만 (임시 A01은 만들지 않는다)
            "tech_spec": ("API_명세서.pdf", config.DATA_DIR / "code_agent" / "outputs" / f"p{pid}_api_spec.pdf"),  # A03 (a03_developer.api_pdf_path)
        }.get(kind, (None, None))]
    pdfs = [(name, path.read_bytes()) for name, path in pdfs if path and path.exists()]

    try:
        notion.replace_markdown(page["page_id"], row["payload"]["markdown"])
        for name, content in pdfs:
            notion.add_pdf(page["page_id"], name, content)
    except Exception as e:
        if notion.is_missing(e):  # Notion에서 페이지를 지웠다 → 기록을 지워 다음 시도 때 새로 만든다
            with get_connection() as conn:
                conn.execute("delete from notion_pages where id = ?", (page["id"],))
        raise

    if row["payload"].get("version_id") and page["url"]:
        with get_connection() as conn:  # 기획서 화면의 [Notion 페이지] 링크
            update(conn, "artifact_versions", row["payload"]["version_id"], external_url=page["url"])


def _newer_exists(row: dict) -> bool:
    """같은 문서의 더 새 게시가 이미 쌓여 있는지. 있으면 이 게시는 건너뛴다.

    예전 게시가 실패했다가 나중에 성공하면 새 내용을 옛 내용으로 덮어쓰게 되므로 막는다.
    """
    with get_connection() as conn:
        newer = fetch_one(
            conn,
            "select id from notifications where channel = 'notion' and project_id = ? and recipient = ? and id > ?",
            (row["project_id"], row["recipient"], row["id"]),
        )
    return newer is not None


def send_pending(sender=None, notion=None) -> int:
    """보낼 차례인 알림과 게시를 처리한다. 처리한 수를 돌려준다. NOTIFY_ENABLED가 꺼져 있으면 아무것도 안 한다.

    sender: Slack 보내기 함수. 테스트에서 가짜를 넣을 때 쓴다. 기본은 integrations.slack.send
    notion: Notion 모듈. 테스트에서 가짜를 넣을 때 쓴다. 기본은 integrations.notion
    """
    if not config.NOTIFY_ENABLED:
        return 0

    with get_connection() as conn:
        rows = fetch_all(
            conn,
            "select * from notifications where status in ('pending', 'failed') "
            "and attempts < ? and next_try_at <= ? order by id limit 20",
            (config.NOTIFY_MAX_ATTEMPTS, now()),
        )

    sent = 0
    for row in rows:
        attempts = row["attempts"] + 1
        try:
            # 바깥 호출은 DB 연결 밖에서 한다. MCP 관련 코드는 실제로 보낼 때만 불러온다
            if row["channel"] == "notion":
                if _newer_exists(row):
                    with get_connection() as conn:
                        update(conn, "notifications", row["id"], status="sent", attempts=attempts, sent_at=now(),
                               last_error="더 새 내용이 있어 건너뜀")
                    continue
                if notion is None:
                    from integrations import notion
                _publish_notion(row, notion)
            else:
                if sender is None:
                    from integrations import slack
                    sender = slack.send
                sender(row["recipient"], row["payload"]["text"])
        except Exception as e:
            wait = config.NOTIFY_RETRY_SECONDS * 2 ** (attempts - 1)  # 30초, 60초, 120초 ...
            next_try = (datetime.now(timezone.utc) + timedelta(seconds=wait)).isoformat(timespec="milliseconds")
            error = _scrub(str(e) or type(e).__name__)
            log.warning("%s 실패 (%s/%s): id=%s %s", row["channel"], attempts, config.NOTIFY_MAX_ATTEMPTS, row["id"], error)
            with get_connection() as conn:
                update(conn, "notifications", row["id"], status="failed", attempts=attempts,
                       next_try_at=next_try, last_error=error)
            continue
        with get_connection() as conn:
            update(conn, "notifications", row["id"], status="sent", attempts=attempts, sent_at=now(), last_error=None)
        sent += 1
    return sent