"""3.2 프로젝트, 3.3 대화, 3.8 멤버와 역할."""

from fastapi import APIRouter, Request, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

import config
from db import fetch_all, fetch_one, get_connection, update
from integrations import github
from integrations.mcp_client import McpError
from services import artifacts, jobs, members, notify, planning, sessions, views
from workspace_server import gitops

router = APIRouter(prefix="/api/projects", tags=["projects"])

MAX_TXT_BYTES = 500_000

# ── 프로젝트 ──────────────────────────────────────────────


class NewMember(BaseModel):
    login_id: str
    roles: list[str] = Field(default_factory=list)


class ProjectRequest(BaseModel):
    name: str
    members: list[NewMember] = Field(default_factory=list)  # 만들면서 같이 초대할 팀원
    repository: str = ""  # 만들 GitHub 저장소 이름 (ORBIT_CREATE_REPOSITORY=true일 때 필수)

def _read_txt(file: UploadFile) -> str:
    """올린 txt 파일을 글로 바꾼다. UTF-8을 먼저 보고, 안 되면 Windows메모장 기본으로 읽는다."""

    if not(file.filename or "").lower().endswith(".txt"):
        raise HTTPException(status_code=400, detail="txt 파일만 올릴 수 있습니다.")
    raw = file.file.read(MAX_TXT_BYTES + 1)
    if len(raw) > MAX_TXT_BYTES:
        raise HTTPException(status_code=413, detail="파일이 너무 큽니다 (500KB 까지)")
    for encoding in ("utf-8-sig", "cp949"):
        try:
            return raw.decode(encoding).replace("\r\n", "\n").strip()
        except UnicodeDecodeError:
            pass
    raise HTTPException(status_code=400, detail="파일을 읽을 수 없습니다. UTF-8로 저장해주세요.")

def _updated_at(conn, project: dict) -> str:
    """마지막 메시지나 에이전트 작업 시각. 없으면 만든 시각."""
    msg = fetch_one(conn, "select created_at from messages where project_id = ? order by id desc limit 1", (project["id"],))
    step = fetch_one(conn, "select created_at from run_steps where project_id = ? order by id desc limit 1", (project["id"],))
    times = [row["created_at"] for row in (msg, step) if row is not None]
    return max(times) if times else project["created_at"]

def _github_invite(conn, project: dict, user_ids: list[int], announce: bool = True) -> tuple[list[str], dict[int, dict]]:
    """프로젝트 저장소에 협력자로 초대한다. 실패해도 프로젝트는 그대로 두고 (실패 목록, {user_id: 초대}) 반환.

    초대 메일은 GitHub이 그 사람의 GitHub 메일로 보낸다. GitHub 아이디가 없는 사람, 저장소 주인은 건너뛴다.
    announce=True면 초대마다 Slack 안내를 따로 보낸다. False면 부른 쪽이 초대 정보를 다른 알림에 넣어 보낸다.
    """
    if not project.get("repository"):
        return [], {}
    failures, invites = [], {}
    for uid in user_ids:
        u = fetch_one(conn, "select * from users where id = ?", (uid,))
        if not u or not u["github_login"]:
            continue
        try:
            invite = github.add_collaborator(project["repository"], u["github_login"])
        except McpError as e:
            failures.append(f"{u['name']}: {e}")
            continue
        if invite["status"] == "invited":  # 이미 협력자이거나 저장소 주인이면 알릴 것이 없다
            invites[uid] = invite
            if announce:
                notify.github_invited(conn, project, u, invite)
    return failures, invites


def _announce_joined(conn, project: dict, by: dict, user_ids: list[int], invites: dict[int, dict]) -> None:
    """초대된 멤버마다 Slack 개인 메시지 (역할, 프로젝트 링크, GitHub 초대가 있으면 그 수락 링크)."""
    for uid in user_ids:
        u = fetch_one(conn, "select * from users where id = ?", (uid,))
        notify.member_joined(conn, project, u, by, invites.get(uid))


@router.get("")
def list_projects(request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        items = []
        for p in members.my_projects(conn, user["id"]):
            state = views.project_state(conn, p)
            items.append({
                "id": p["id"],
                "name": p["name"],
                "roles": members.roles_of(conn, p["id"], user["id"]),
                "current_step": state["current_step"],
                "status": state["status"],
                "updated_at": _updated_at(conn, p),
                "my_pending_approvals": views.pending_for(conn, p["id"], user["id"]),
            })
        return {"projects": items}


@router.post("", status_code=201)
def create_project(body: ProjectRequest, request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        repo_name = body.repository.strip()
        if config.CREATE_REPOSITORY:
            if not repo_name:
                raise HTTPException(status_code=400, detail="GitHub 저장소 이름을 입력해 주세요.")
            problem = github.check_repo_name(repo_name)
            if problem:
                raise HTTPException(status_code=400, detail=problem)

        pid = members.create_project(conn, body.name, user)
        # 같이 초대할 팀원. 한 명이라도 실패하면 오류가 나서 프로젝트도 만들어지지 않는다 (같은 연결에서 되돌림)
        project = fetch_one(conn, "select * from projects where id = ?", (pid,))
        invited = []
        for m in body.members:
            if m.login_id.strip() == user["login_id"]:
                continue  # 만든 사람은 이미 멤버
            invited.append(members.invite(conn, project, user, m.login_id, m.roles, None))

        # 저장소는 맨 마지막에 만든다: 위 검사(이름, 초대)가 모두 통과한 뒤에만 GitHub에 무언가 생긴다.
        # 만들기가 실패하면 오류가 나서 프로젝트와 초대도 되돌려진다
        if config.CREATE_REPOSITORY:
            try:
                full_name = github.create_repository(repo_name, f"Orbit 프로젝트: {project['name']}")
            except McpError as e:
                raise HTTPException(status_code=502, detail=f"GitHub 저장소를 만들지 못해 프로젝트도 만들지 않았습니다. {e}") from e
            update(conn, "projects", pid, repository=full_name)
            # 작업 폴더를 저장소 이름으로 만든다 (guards.workspace_dir와 같은 이름. 아직 커밋 전이라 그 함수는 쓰지 못한다)
            gitops.ensure_repo(config.WORKSPACE_ROOT / full_name.split("/")[-1])

        # 저장소가 생겼으면 만든 사람과 같이 초대한 팀원을 협력자로 초대한다.
        # 초대 실패(아이디 오타 등)로는 프로젝트를 되돌리지 않는다. 저장소는 이미 GitHub에 생겼기 때문
        project = fetch_one(conn, "select * from projects where id = ?", (pid,))
        failures, invites = _github_invite(conn, project, [user["id"], *invited], announce=False)
        # Slack: 만든 사람에게 "만들었습니다", 같이 초대한 팀원에게 "초대됐습니다" (GitHub 초대 안내도 같은 메시지에)
        notify.project_created(conn, project, user, invites.get(user["id"]))
        _announce_joined(conn, project, user, invited, invites)
        return {"id": pid, "repository": project["repository"], "github_failures": failures}


@router.get("/{pid}")
def get_project(pid: int, request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        project, roles = members.project_access(conn, pid, user)
        return {
            "id": project["id"],
            "name": project["name"],
            "created_by": project["created_by"],
            "is_owner": project["created_by"] == user["id"],
            "has_ui": project["has_ui"],
            "repository": project["repository"],
            "roles": roles,
            **views.project_state(conn, project),
        }


# ── 대화 ──────────────────────────────────────────────────


class Answer(BaseModel):
    question_id: int
    body: str | None = None


class MessageRequest(BaseModel):
    kind: str  # description | answer | revision
    body: str = ""
    answers: list[Answer] = Field(default_factory=list)


@router.get("/{pid}/messages")
def get_messages(pid: int, request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        members.project_access(conn, pid, user)

        latest = artifacts.latest(conn, pid, "planning")
        features, feature_items, unknown = [], [], 0
        if latest is not None:
            bundle = artifacts.planning_bundle(latest)
            scope = bundle["planning"].get("release_scope", {}).get("features", [])
            features = [f["name"] for f in scope]
            # 화면의 "정리한 기능": FEAT-001 점검 시간 안내
            feature_items = [{"id": f.get("id"), "name": f["name"]} for f in scope]
            unknown = sum(c.get("origin") == "미정" for c in bundle["criteria"])
        questions = [q for q in planning.list_questions(conn, pid) if q["status"] != "dropped"]
        # 보낸 사람 이름 (피그마: 말풍선 위 "김메이커")
        names = {u["id"]: u["name"] for u in fetch_all(conn, "select id, name from users")}

        return {
            "messages": [
                {"id": m["id"], "sender": m["sender"], "kind": m["kind"], "body": m["body"], "created_at": m["created_at"],
                 "author": names.get(m["user_id"]) if m["sender"] == "user" else None}
                for m in planning.list_messages(conn, pid)
            ],
            "questions": [
                {"id": q["id"], "body": q["body"], "status": q["status"], "required": q["required"], "field_path": q["field_path"]}
                for q in questions
            ],
            "summary": {
                "features": features,
                "feature_items": feature_items,
                "open_questions": sum(q["status"] == "open" for q in questions),
                "unknown_count": unknown,
                "planning_version": latest["version"] if latest else None,
            },
            "processing": planning.processing(conn, pid),
            "locked": latest is not None and latest["status"] == "confirmed",
            "error": planning.last_a01_error(conn, pid),
        }


@router.post("/{pid}/messages", status_code=202)
def post_message(pid: int, body: MessageRequest, request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        project, _ = members.project_access(conn, pid, user)
        answers = [a.model_dump() for a in body.answers]
        message_id = planning.receive_message(conn, project, user, body.kind, body.body, answers)

    # 메시지를 저장(커밋)한 뒤 A01이 기획서 초안을 새로 만든다
    jobs.submit_a01(pid)
    return {"message_id": message_id}

@router.post("/{pid}/messages/file", status_code=202)
def post_message_file(pid: int, request: Request, file: UploadFile = File(...), kind: str = Form("description"), note: str = Form("")):
    if kind == "answer":
        raise HTTPException(status_code=400, detail="질문에 대한 답은 입력창으로 보내 주세요.")
    with get_connection() as conn:
        # 로그인과 프로젝트 권한을 먼저 본 뒤에 파일을 읽는다
        user = sessions.get_login_user(conn, request)
        project, _ = members.project_access(conn, pid, user)
        text = "\n\n".join(p for p in (note.strip(), _read_txt(file)) if p)
        message_id = planning.receive_message(conn, project, user, kind, text, [])

    jobs.submit_a01(pid)
    return {"message_id": message_id}

# ── 멤버와 역할 ───────────────────────────────────────────


class InviteRequest(BaseModel):
    login_id: str
    roles: list[str] = Field(default_factory=list)
    slack_user_id: str | None = None
    github_login: str | None = None  # 넣으면 계정의 GitHub 아이디를 바꾸고, 저장소가 있으면 협력자로 초대한다


class MemberUpdateRequest(BaseModel):
    roles: list[str] | None = None
    slack_user_id: str | None = None
    github_login: str | None = None


@router.get("/{pid}/members")
def get_members(pid: int, request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        project, _ = members.project_access(conn, pid, user)
        rows = members.list_members(conn, pid)
        names = {m["user_id"]: m["name"] for m in rows}
        return {
            "members": [
                {
                    "user_id": m["user_id"], "login_id": m["login_id"], "name": m["name"], "roles": m["roles"],
                    "slack_user_id": m["slack_user_id"],
                    "github_login": m["github_login"],
                    "invited_by": names.get(m["invited_by"]) if m["invited_by"] else None,
                    "is_owner": m["user_id"] == project["created_by"],
                }
                for m in rows
            ],
            "gates": [
                {"gate": gate, "role": role, "owners": [m["name"] for m in rows if role in m["roles"]]}
                for gate, role in members.GATE_ROLE.items()
            ],
            "gates_without_owner": members.gates_without_owner(conn, pid),
            "can_edit": project["created_by"] == user["id"],
            "repository": project["repository"],
        }


@router.get("/{pid}/members/candidates")
def member_candidates(pid: int, request: Request, q: str = ""):
    """초대 창의 아이디 칸: 사내 아이디나 이름 일부로 찾고, Slack과 GitHub 아이디를 같이 돌려준다"""
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        project, _ = members.project_access(conn, pid, user)
        return {"users": members.search_users(conn, project, user, q)}


@router.post("/{pid}/members", status_code=201)
def invite_member(pid: int, body: InviteRequest, request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        project, _ = members.project_access(conn, pid, user)
        uid = members.invite(conn, project, user, body.login_id, body.roles, body.slack_user_id, body.github_login)
        failures, invites = _github_invite(conn, project, [uid], announce=False)
        _announce_joined(conn, project, user, [uid], invites)
        return {"user_id": uid, "github_failures": failures}


@router.patch("/{pid}/members/{uid}")
def update_member(pid: int, uid: int, body: MemberUpdateRequest, request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        project, _ = members.project_access(conn, pid, user)
        before = fetch_one(conn, "select github_login from users where id = ?", (uid,))
        members.update_member(conn, project, user, uid, body.roles, body.slack_user_id, body.github_login)
        after = fetch_one(conn, "select github_login from users where id = ?", (uid,))
        # GitHub 아이디를 새로 넣거나 바꿨으면 그 아이디로 협력자 초대 (같은 값이면 다시 보내지 않는다)
        failures = []
        if after and after["github_login"] and after["github_login"] != (before or {}).get("github_login"):
            failures, _ = _github_invite(conn, project, [uid])
        return {"ok": True, "github_failures": failures}
