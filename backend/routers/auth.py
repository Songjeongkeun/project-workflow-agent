"""3.1 로그인, 3.9 상태 확인."""

from fastapi import APIRouter, Request
from pydantic import BaseModel

import config
from db import get_connection
from services import approvals, members, sessions

router = APIRouter(prefix="/api", tags=["auth"])


class LoginRequest(BaseModel):
    login_id: str
    password: str


@router.post("/auth/login")
def login(body: LoginRequest):
    with get_connection() as conn:
        token, user = sessions.login(conn, body.login_id.strip(), body.password)
        return {"token": token, "user": {"id": user["id"], "login_id": user["login_id"], "name": user["name"]}}


@router.post("/auth/logout")
def logout(request: Request):
    with get_connection() as conn:
        sessions.logout(conn, request)
        return {"ok": True}


@router.get("/me")
def me(request: Request):
    with get_connection() as conn:
        user = sessions.get_login_user(conn, request)
        projects = [
            {"id": p["id"], "name": p["name"], "roles": members.roles_of(conn, p["id"], user["id"])}
            for p in members.my_projects(conn, user["id"])
        ]
        return {
            "id": user["id"],
            "login_id": user["login_id"],
            "name": user["name"],
            "slack_user_id": user["slack_user_id"],
            "projects": projects,
            "pending_approvals": len(approvals.inbox_pending(conn, user["id"])),
            # 새 프로젝트 창에 GitHub 저장소 이름 칸을 보일지 (서버가 저장소를 만드는 설정일 때)
            "create_repository": config.CREATE_REPOSITORY,
        }


@router.get("/users")
def list_users(request: Request):
    """팀원 목록 (새 프로젝트에 초대할 사람 고르기). 로그인한 사람만, 이름과 아이디만 보여 준다."""
    with get_connection() as conn:
        sessions.get_login_user(conn, request)
        rows = conn.execute("select id, login_id, name from users order by name").fetchall()
        return {"users": [{"id": r["id"], "login_id": r["login_id"], "name": r["name"]} for r in rows]}


@router.get("/health")
def health():
    with get_connection() as conn:
        conn.execute("select 1")
    return {"status": "ok"}
