"""에이전트가 일을 마칠 때마다 결과물을 GitHub 브랜치에 올린다.

- A01, A02의 결과물은 문서다. 문서 폴더로 커밋을 만들어 올린다 (프로젝트 저장소면 기본 브랜치 위 docs/ 아래로).
- A03~A05의 결과물은 작업 공간의 커밋이다. 그 커밋을 그대로 올린다.
- 실패해도 실행은 멈추지 않는다. 로그만 남긴다.
- 배포까지 끝나면 올린 브랜치마다 기본 브랜치(main)로 PR을 연다 (프로젝트 저장소일 때만, 병합은 사람이).
"""

import json
import logging
import shutil
from pathlib import Path

import config
from db import fetch_one, get_connection
from integrations import github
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
            source = config.DATA_DIR / version["content_path"]
            message = f"{agent} {version['kind']} v{version['version']}"
            if project["repository"]:
                # 프로젝트 저장소면 기본 브랜치 위에 docs/ 폴더로 올려 PR을 열 수 있게 한다
                sha = _commit_docs(source, root, repository, DOC_FOLDER[agent], message)
            else:
                sha = _commit_folder(source, root, message)
        else:
            root, sha = workspace_dir(project_id), run and run[SHA[agent]]
            if not sha:
                return
        _push(root, sha, repository, branch)
        log.info("브랜치 게시: %s %s %s", repository, branch, sha[:12])
    except Exception:
        log.exception("브랜치 게시 실패: project=%s, agent=%s", project_id, agent)


# ── 기본 브랜치(main)와 잇기, 배포 뒤 PR ─────────────────────────
# 저장소를 만들 때 생긴 main(README 커밋)과 Orbit의 커밋이 서로 다른 이력에서 시작하면
# GitHub이 PR을 거절한다("no history in common"). 그래서 코드와 문서 모두 main 위에 쌓는다.

DOC_FOLDER = {"A01": "docs/planning", "A02": "docs/screen_plan"}  # 문서 브랜치에서 문서가 들어갈 폴더


def _git_env(repository: str) -> dict | None:
    """GitHub 주소면 push 인증을 실어 준다 (테스트의 폴더 저장소는 필요 없다)."""
    from workspace_server.server import _push_env

    return _push_env() if _remote(repository).startswith("https://") else None


def _fetch_base(root: Path, repository: str) -> str:
    """저장소의 기본 브랜치를 받아 FETCH_HEAD에 둔다. 기본 브랜치 이름을 돌려준다."""
    base = github.default_branch(repository)
    gitops.git(root, "fetch", _remote(repository), base, timeout=120, env=_git_env(repository))
    return base


def connect_to_main(root: Path, repository: str) -> None:
    """작업 공간이 GitHub 기본 브랜치와 이력을 공유하게 한다. 이미 이어져 있으면 아무것도 안 한다."""
    gitops.ensure_repo(root)
    base = _fetch_base(root, repository)
    try:
        gitops.git(root, "rev-parse", "--verify", "HEAD")
    except RuntimeError:
        gitops.git(root, "reset", "--hard", "FETCH_HEAD")  # 아직 커밋이 없는 작업 공간은 main에서 시작한다
        return
    try:
        gitops.git(root, "merge-base", "HEAD", "FETCH_HEAD")
        return  # 이미 이어져 있다
    except RuntimeError:
        pass
    if gitops.git(root, "status", "--porcelain"):
        raise RuntimeError("커밋 안 된 변경이 있어 기본 브랜치와 잇지 못했습니다")
    # 겹치는 파일(README 등)은 작업 공간 쪽을 남긴다
    gitops.git(root, "-c", "user.name=Orbit", "-c", "user.email=orbit@orbit.local",
               "merge", "--allow-unrelated-histories", "-X", "ours", "-m", f"Connect to {base}", "FETCH_HEAD")


def prepare_workspace(project_id: int) -> None:
    """A03을 시작하기 전에 부른다. A03이 기준 커밋을 정하기 전에 이어야 G3가 main의 파일을 계획 밖 변경으로 보지 않는다.
    프로젝트 저장소가 없거나 브랜치를 올리지 않는 설정이면 아무것도 안 한다. 실패해도 실행은 멈추지 않는다."""
    if not config.PUBLISH_BRANCHES:
        return
    try:
        with get_connection() as conn:
            project = fetch_one(conn, "select * from projects where id = ?", (project_id,))
        if project and project["repository"]:
            connect_to_main(workspace_dir(project_id), project["repository"])
    except Exception:
        log.exception("기본 브랜치와 잇기 실패: project=%s", project_id)


def _commit_docs(source: Path, repo: Path, repository: str, folder: str, message: str) -> str:
    """기본 브랜치를 받아 그 위에 source 폴더의 파일을 folder 아래로 커밋하고 SHA를 돌려준다."""
    gitops.ensure_repo(repo)
    _fetch_base(repo, repository)
    gitops.git(repo, "checkout", "-f", "-B", "docs", "FETCH_HEAD")  # 매번 최신 기본 브랜치에서 시작
    gitops.git(repo, "clean", "-fd")
    target = repo / folder
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    for f in source.iterdir():
        if f.is_file():
            shutil.copy(f, target / f.name)
    gitops.git(repo, "add", "-A")
    if gitops.git(repo, "status", "--porcelain"):
        gitops.git(repo, "-c", "user.name=Orbit", "-c", "user.email=orbit@orbit.local", "commit", "-m", message)
    return gitops.git(repo, "rev-parse", "HEAD")


def open_pull_requests(project_id: int, run_id: int) -> list[dict]:
    """배포까지 끝난 실행의 브랜치마다 기본 브랜치로 PR을 연다. 프로젝트 저장소가 있을 때만.

    공용 저장소(p{id}/...)의 main에는 열지 않는다. 병합은 사람이 한다.
    브랜치 하나가 실패해도 나머지는 연다. 결과 목록을 돌려준다 (status는 github.open_pull_request 참고, 실패는 failed).
    """
    if not config.PUBLISH_BRANCHES:
        return []
    with get_connection() as conn:
        project = fetch_one(conn, "select * from projects where id = ?", (project_id,))
        run = fetch_one(conn, "select * from runs where id = ?", (run_id,))
        plan = fetch_one(conn, "select target from run_plans where id = ?", (run["plan_id"],))
    repository = project["repository"]
    if not repository:
        return []
    target = plan["target"] if isinstance(plan["target"], dict) else json.loads(plan["target"])
    branches = [BRANCH[a] for a in BRANCH]
    if target.get("repository") == repository and target.get("branch"):
        branches.append(target["branch"])  # A05가 G4 승인대로 올린 배포 브랜치 (release/p{id})
    try:
        base = github.default_branch(repository)
    except Exception as e:
        log.exception("PR을 열지 못했습니다: %s", repository)
        return [{"branch": b, "status": "failed", "url": None, "reason": str(e)} for b in branches]

    sha = (run["pushed_sha"] or "")[:12]
    body = (
        f"Orbit 실행 {run_id}이 배포까지 마쳤습니다.\n\n"
        f"- 배포한 커밋: {sha}\n- 배포 주소: {run['deployment_url'] or '-'}\n\n"
        "Orbit이 연 PR입니다. 검토한 뒤 사람이 병합합니다."
    )
    results = []
    for branch in branches:
        try:
            results.append(github.open_pull_request(repository, branch, base, f"[Orbit] {project['name']} 실행 {run_id} · {branch}", body))
        except Exception as e:
            log.exception("PR을 열지 못했습니다: %s %s", repository, branch)
            results.append({"branch": branch, "status": "failed", "url": None, "reason": str(e)})
    return results
