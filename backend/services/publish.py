"""에이전트가 일을 마칠 때마다 결과물을 GitHub 브랜치에 올린다.

- A01, A02의 결과물은 문서다. 문서 폴더로 커밋을 만들어 올린다.
- A03~A05의 결과물은 작업 공간의 커밋이다. 그 커밋을 그대로 올린다.
- 실패해도 실행은 멈추지 않는다. 로그만 남긴다.
"""

import logging
import shutil
from pathlib import Path

import config
from db import fetch_one, get_connection
from services import artifacts
from workspace_server import gitops
from workspace_server.guards import workspace_dir

log = logging.getLogger(__name__)

# git 브랜치 이름에는 ":"을 쓸 수 없어서 "/"로 나눈다.
BRANCH = {
    "A01": "A01/planning_agent",
    "A02": "A02/design_agent",
    "A03": "A03/code_agent",
    "A04": "A04/test_agent",
    "A05": "A05/deployer",
}
KIND = {"A01": "planning", "A02": "screen_plan"}  # 문서 결과물의 종류
SHA = {"A03": "candidate_sha", "A04": "tested_sha", "A05": "pushed_sha"}  # 코드 결과물의 커밋이 적힌 칸

def _remote(repository: str) -> str:
    return f"https://github.com/{repository}.git"

def _push(root: Path, sha: str, repository: str, branch: str) -> None:
    from workspace_server.server import _push_env

    gitops.git(root, "push", "--force", _remote(repository), f"{sha}:refs/heads/{branch}", timeout=120, env=_push_env())

def _commit_folder(source: Path, repo: Path, message: str) -> str:
    """source 폴더의 파일을 repo에 옮겨 커밋하고 그 SHA를 돌려준다.""" 
    gitops.ensure_repo(repo)
    for old in repo.iterdir():
        if old.is_file():
            old.unlink()
    for f in source.iterdir():
        if f.is_file():
            shutil.copy(f, repo / f.name)
    gitops.git(repo, "add", "-A")
    if gitops.git(repo, "status", "--porcelain"):
        gitops.git(repo, "-c", "user.name=Orbit", "-c", "user.email=orbit@orbit.local", "commit", "-m", message)
    return gitops.git(repo, "rev-parse", "HEAD")

def _target(project: dict, agent: str) -> tuple[str, str]:
    """(저장소, 브랜치). 프로젝트 저장소가 없으면 공용 저장소를 쓴다 (저장소가 없으면 "")."""
    if project["repository"]:
        return project["repository"], BRANCH[agent]
    # 공용 저장소를 같이 쓰면 프로젝트끼리 덮어쓰지 않게 앞에 프로젝트 번호를 붙인다.
    return config.DEPLOY_REPOSITORY, f"p{project['id']}/{BRANCH[agent]}"


def branch_url(project: dict, agent: str) -> str | None:
    """그 에이전트의 브랜치가 열리는 GitHub 주소. 브랜치를 올리지 않는 설정이면 None."""
    repository, branch = _target(project, agent)
    if not config.PUBLISH_BRANCHES or not repository:
        return None
    return f"https://github.com/{repository}/tree/{branch}"


def publish(project_id: int, agent: str, run_id: int | None = None) -> None:
    """agent의 최신 결과물을 그 에이전트의 브랜치에 올린다. DB에 결과를 저장한 뒤에 호출"""
    if not config.PUBLISH_BRANCHES:
        return
    try:
        with get_connection() as conn:
            project = fetch_one(conn, "select * from projects where id = ?", (project_id,))
            run = fetch_one(conn, "select * from runs where id = ?", (run_id,)) if run_id else None
            version = artifacts.latest(conn, project_id, KIND[agent]) if agent in KIND else None

        repository, branch = _target(project, agent)
        if not repository:
            return

        if agent in KIND:
            if version is None:
                return
            root = config.DATA_DIR / "publish" / f"p{project_id}" / agent
            sha = _commit_folder(config.DATA_DIR / version["content_path"], root, f"{agent} {version['kind']} v{version['version']}")
        else:
            root, sha = workspace_dir(project_id), run and run[SHA[agent]]
            if not sha:
                return
        _push(root, sha, repository, branch)
        log.info("브랜치 게시: %s %s %s", repository, branch, sha[:12])
    except Exception:
        log.exception("브랜치 게시 실패: project=%s, agent=%s", project_id, agent)
