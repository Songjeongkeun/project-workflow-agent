"""에이전트가 일을 마칠 때마다 결과물을 GitHub 브랜치에 올린다.

- A01, A02의 결과물은 문서다. 문서 폴더로 커밋을 만들어 올린다 (프로젝트 저장소면 기본 브랜치 위 docs/ 아래로).
- A06의 결과물은 QA 보고서 PDF다. 문서처럼 올린다 (docs/qa/QA_보고서.pdf).
- A03~A05의 결과물은 작업 공간의 커밋이다. 그 커밋을 그대로 올린다.
- 실패해도 실행은 멈추지 않는다. 로그만 남긴다.
- 배포까지 끝나면 올린 브랜치마다 기본 브랜치(main)로 PR을 연다 (프로젝트 저장소일 때만).
  ORBIT_AUTO_MERGE_PRS=true면 그 PR을 바로 병합하고, 아니면 사람이 병합한다.
"""

import json
import logging
import re
import shutil
import time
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
    "A06": "A06/qa_agent",
}
KIND = {"A01": "planning", "A02": "screen_plan"}  # 문서 결과물의 종류
QA_REPORT = "QA_보고서.pdf"  # A06 보고서를 올릴 이름 (늘 같은 이름으로 덮어써 최신 것 하나만 보인다)
SHA = {"A03": "candidate_sha", "A04": "tested_sha", "A05": "pushed_sha"}  # 코드 결과물의 커밋이 적힌 칸

def _remote(repository: str) -> str:
    return f"https://github.com/{repository}.git"

def _push(root: Path, sha: str, repository: str, branch: str) -> None:
    from workspace_server.server import _push_env

    gitops.git(root, "push", "--force", _remote(repository), f"{sha}:refs/heads/{branch}", timeout=120, env=_push_env())

def _extra_files(project_id: int, agent: str) -> dict[str, Path]:
    """산출물 폴더 밖에 있어 문서와 같이 올릴 파일 {올릴 이름: 원본}. 원본이 없으면 뺀다.
    A01: Notion에 붙이는 기획서 PDF (늘 같은 이름으로 덮어써 최신 것 하나만 보인다)."""
    files = {}
    if agent == "A01":
        files["기획서.pdf"] = artifacts.planning_pdf(project_id)  # 지금 기획서로 만든 PDF가 아니면 None
    if agent == "A02":
        files |= _screen_images(project_id)
    return {name: path for name, path in files.items() if path and path.is_file()}


SCREEN_FOLDER = "screens"  # A02 화면 그림을 넣는 하위 폴더


def _safe_name(text: str) -> str:
    """파일 이름에 쓸 수 없는 글자를 _로 바꾼다 (화면 이름은 사람이 쓴 글이다)."""
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", text).strip(" .") or "screen"


def _screen_images(project_id: int) -> dict[str, Path]:
    """A02: Figma 화면 그림 {screens/SCR-001_화면 이름.png: 내려받은 파일}.

    FIGMA_TOKEN이 없거나 그림을 받지 못하면 그 그림만 빠진다 (화면 계획은 그대로 올린다).
    Codex·LLM은 부르지 않고 Figma API만 쓴다. 선명하게 2배로 받는다.
    """
    if not config.FIGMA_TOKEN:
        return {}
    from integrations import figma
    from services import agent_screen

    try:
        with get_connection() as conn:
            urls = agent_screen.figma_images(conn, project_id, scale=2)
            version = artifacts.latest(conn, project_id, "screen_plan")
            screens = artifacts.read_json(version, "screen_plan.json").get("screens", []) if version else []
    except Exception:
        log.warning("화면 그림 주소를 받지 못했습니다: project=%s", project_id, exc_info=True)
        return {}
    names = {s.get("screen_id"): s.get("name") or "" for s in screens}
    folder = config.DATA_DIR / "publish" / f"p{project_id}" / "A02_screens"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    files = {}
    for screen_id, url in sorted(urls.items()):
        name = _safe_name(f"{screen_id}_{names.get(screen_id, '')}".rstrip("_")) + ".png"
        try:
            (folder / name).write_bytes(figma.download(url))
            files[f"{SCREEN_FOLDER}/{name}"] = folder / name
        except Exception:
            log.warning("화면 그림을 받지 못했습니다: project=%s, %s", project_id, screen_id, exc_info=True)
    return files


def _qa_report(run: dict | None) -> Path | None:
    """A06: 이 실행의 마지막 QA 보고서 PDF. 보고서를 만들지 못했으면 None."""
    from services.controller import load_qa  # controller가 이 모듈을 불러 쓰므로 여기서 부른다

    qa = load_qa(run) if run else None
    path = Path(qa["report_path"]) if qa and qa.get("report_path") else None
    return path if path and path.is_file() else None


def _copy_into(source: Path | None, target: Path, extra: dict[str, Path] | None) -> None:
    for f in source.iterdir() if source else ():
        if f.is_file():
            shutil.copy(f, target / f.name)
    for name, path in (extra or {}).items():
        (target / name).parent.mkdir(parents=True, exist_ok=True)  # screens/처럼 하위 폴더에 넣는 파일
        shutil.copy(path, target / name)


def _commit_folder(source: Path | None, repo: Path, message: str, extra: dict[str, Path] | None = None) -> str:
    """source 폴더의 파일(과 extra)을 repo에 옮겨 커밋하고 그 SHA를 돌려준다."""
    gitops.ensure_repo(repo)
    for old in repo.iterdir():  # 지난번에 올린 파일과 폴더(screens/)를 비운다
        if old.name == ".git":
            continue
        shutil.rmtree(old) if old.is_dir() else old.unlink()
    _copy_into(source, repo, extra)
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

        if agent in DOC_FOLDER:
            root = config.DATA_DIR / "publish" / f"p{project_id}" / agent
            if agent == "A06":
                report = _qa_report(run)
                if report is None:
                    return
                source, extra = None, {QA_REPORT: report}
                message = f"A06 QA 보고서 (실행 {run_id}, 커밋 {(run['tested_sha'] or '')[:12]})"
            else:
                if version is None:
                    return
                source = config.DATA_DIR / version["content_path"]
                message = f"{agent} {version['kind']} v{version['version']}"
                extra = _extra_files(project_id, agent)
            if project["repository"]:
                # 프로젝트 저장소면 기본 브랜치 위에 docs/ 폴더로 올려 PR을 열 수 있게 한다
                sha = _commit_docs(source, root, repository, DOC_FOLDER[agent], message, extra)
            else:
                sha = _commit_folder(source, root, message, extra)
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

DOC_FOLDER = {"A01": "docs/planning", "A02": "docs/screen_plan", "A06": "docs/qa"}  # 문서 브랜치에서 문서가 들어갈 폴더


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


def _commit_docs(source: Path | None, repo: Path, repository: str, folder: str, message: str,
                 extra: dict[str, Path] | None = None) -> str:
    """기본 브랜치를 받아 그 위에 source 폴더의 파일(과 extra)을 folder 아래로 커밋하고 SHA를 돌려준다."""
    gitops.ensure_repo(repo)
    _fetch_base(repo, repository)
    gitops.git(repo, "checkout", "-f", "-B", "docs", "FETCH_HEAD")  # 매번 최신 기본 브랜치에서 시작
    gitops.git(repo, "clean", "-fd")
    target = repo / folder
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    _copy_into(source, target, extra)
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
        + ("Orbit이 연 PR입니다. 배포까지 마친 결과라 Orbit이 바로 병합합니다."
           if config.AUTO_MERGE_PRS else "Orbit이 연 PR입니다. 검토한 뒤 사람이 병합합니다.")
    )
    results = []
    for branch in branches:
        try:
            results.append(github.open_pull_request(repository, branch, base, f"[Orbit] {project['name']} 실행 {run_id} · {branch}", body))
        except Exception as e:
            log.exception("PR을 열지 못했습니다: %s %s", repository, branch)
            results.append({"branch": branch, "status": "failed", "url": None, "reason": str(e)})
    return results


def _merge_order(prs: list[dict]) -> list[dict]:
    """코드는 가장 앞선 커밋(배포 브랜치 → A05 → A04 → A03)부터, 그다음 문서(A01, A02, A06).
    배포 브랜치를 먼저 병합하면 같은 커밋을 가진 A03~A05 PR은 GitHub이 병합된 것으로 바꾼다."""
    docs = [BRANCH["A01"], BRANCH["A02"], BRANCH["A06"]]
    code = [BRANCH["A05"], BRANCH["A04"], BRANCH["A03"]]
    rank = {b: i for i, b in enumerate(code + docs)}
    return sorted(prs, key=lambda pr: rank.get(pr["branch"], -1))  # 배포 브랜치(release/...)가 맨 앞


def merge_pull_requests(project_id: int, run_id: int, prs: list[dict]) -> list[dict]:
    """open_pull_requests가 연 PR을 기본 브랜치에 병합한다. 각 PR에 merge(merged / already / failed)를 적어 돌려준다.

    이미 다른 PR로 같은 커밋이 들어가 병합된 것으로 바뀐 PR은 already. 충돌이나 저장소 규칙으로
    병합하지 못한 PR은 failed로 두고 열어 둔다 (사람이 고쳐서 병합한다).
    """
    with get_connection() as conn:
        project = fetch_one(conn, "select * from projects where id = ?", (project_id,))
    repository = project["repository"]
    base = github.default_branch(repository)
    for pr in _merge_order([pr for pr in prs if pr.get("number")]):
        try:
            state = github.pull_request_state(repository, pr["number"])
            if state == "merged" or (state == "open" and github.branch_contained(repository, base, pr["branch"])):
                pr["merge"] = "already"  # 앞에서 병합한 PR에 같은 커밋이 들어 있었다
                continue
            if state != "open":
                continue  # 누가 닫은 PR은 건드리지 않는다
            for attempt in range(3):  # 막 연 PR은 GitHub이 병합 가능 여부를 계산하는 동안 잠깐 거절할 수 있다
                try:
                    github.merge_pull_request(repository, pr["number"], f"Merge {pr['branch']} (Orbit 실행 {run_id})")
                    pr["merge"] = "merged"
                    break
                except Exception:
                    if attempt == 2 or github.pull_request_state(repository, pr["number"]) != "open":
                        raise
                    time.sleep(3)
        except Exception as e:
            log.exception("PR을 병합하지 못했습니다: %s #%s", repository, pr["number"])
            try:
                merged_meanwhile = github.pull_request_state(repository, pr["number"]) == "merged"
            except Exception:
                merged_meanwhile = False
            pr["merge"] = "already" if merged_meanwhile else "failed"
            if not merged_meanwhile:
                pr["merge_reason"] = str(e)
    return prs
