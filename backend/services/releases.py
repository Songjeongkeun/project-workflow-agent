"""배포 이력: 배포(A05)가 끝날 때마다 배포 번호(v1, v2, …)를 올리고 그때의 문서를 남긴다.

- 배포 순간의 기획서 PDF(그 실행이 쓴 확정본), API 명세서 PDF(배포한 커밋의 docs/API_명세서.pdf), QA 보고서 PDF를
  data/releases/p{프로젝트}/v{번호}/에 복사해 둔다. 뒤에 기획서를 고쳐도 이 사본은 바뀌지 않는다.
- 기획서·API 명세서 번호는 지금 번호를 그대로 적는다 (바뀌지 않았으면 지난 배포와 같은 번호).
- GitHub: 프로젝트 저장소에 배포한 커밋으로 태그 v{번호}와 릴리스를 만들고 PDF를 릴리스 파일로 붙인다.
- Notion: 프로젝트 아래 "배포 이력" 페이지에 배포마다 하위 페이지를 만들고 PDF를 붙인다 (notify._publish_notion).
- 어느 쪽이 실패해도 배포(실행 done)는 그대로다. 실패는 releases 표와 로그에 남긴다.
"""

import logging
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config
from agents import api_spec_doc
from db import fetch_one, get_connection, insert, update
from services import artifacts
from workspace_server import gitops
from workspace_server.guards import workspace_dir

log = logging.getLogger(__name__)

QA_REPORT = "QA_보고서.pdf"
KST = timezone(timedelta(hours=9), "KST")
# GitHub 릴리스 파일 이름은 한글이 지워지므로 영문으로 바꿔 올린다 (한글 이름은 label로 보인다)
ASSET_NAMES = {"기획서": "plan", "API_명세서": "api_spec", "QA_보고서": "qa_report"}


def asset_name(name: str) -> str:
    """'기획서_v1.pdf' → 'plan_v1.pdf' 처럼 GitHub 릴리스에 올릴 영문 파일 이름."""
    for ko, en in ASSET_NAMES.items():
        name = name.replace(ko, en)
    return name


def day(created_at: str) -> str:
    """배포 날짜 (한국 시간). created_at은 DB의 UTC ISO 문자열."""
    return datetime.fromisoformat(created_at).astimezone(KST).date().isoformat()


def folder(project_id: int, number: int) -> Path:
    return config.DATA_DIR / "releases" / f"p{project_id}" / f"v{number}"


def tag(number: int) -> str:
    return f"v{number}"


def _deployed_api_pdf(project_id: int, sha: str) -> bytes | None:
    """배포한 커밋에 든 API 명세서 PDF. 꺼내지 못하면 A03이 마지막으로 만든 PDF."""
    try:
        r = subprocess.run(
            ["git", *gitops.SAFE_CONFIG, "show", f"{sha}:docs/{api_spec_doc.FILENAME}"],
            cwd=workspace_dir(project_id), capture_output=True, timeout=60,
        )
        if r.returncode == 0 and r.stdout:
            return r.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    path = config.DATA_DIR / "code_agent" / "outputs" / f"p{project_id}_api_spec.pdf"  # a03_developer.api_pdf_path
    return path.read_bytes() if path.is_file() else None


def record(conn, run: dict, plan: dict, qa: dict | None) -> dict:
    """배포가 끝난 실행의 배포 기록을 만든다 (A05 결과를 반영하는 같은 DB 작업 안에서 부른다).

    plan: 실행 계획 (input_versions에 이 실행이 쓴 기획서 버전), qa: 이 실행의 마지막 QA 결과
    """
    pid = run["project_id"]
    last = fetch_one(conn, "select max(number) as n from releases where project_id = ?", (pid,))
    number = (last["n"] or 0) + 1
    planning = (plan.get("input_versions") or {}).get("planning") or {}
    plan_no = planning.get("version")
    spec = artifacts.latest(conn, pid, "tech_spec")
    spec_no = spec["version"] if spec else None
    sha = run["pushed_sha"] or ""

    out = folder(pid, number)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    files, notes = {}, []

    # 기획서: A01의 PDF는 최신 기획서 것 하나뿐이다. 이 실행이 쓴 버전이 최신일 때만 그 PDF가 맞다
    latest_plan = artifacts.latest(conn, pid, "planning")
    pdf = artifacts.planning_pdf(pid)
    if plan_no and pdf and latest_plan and latest_plan["version"] == plan_no:
        files[f"기획서_v{plan_no}.pdf"] = pdf.read_bytes()
    else:
        notes.append("기획서 PDF 없음 (만들지 못했거나 그 뒤 기획서가 바뀜)")
    api = _deployed_api_pdf(pid, sha) if sha else None
    if api:
        files[f"API_명세서_v{spec_no}.pdf" if spec_no else api_spec_doc.FILENAME] = api
    else:
        notes.append("API 명세서 PDF 없음")
    report = Path(qa["report_path"]) if qa and qa.get("report_path") else None
    if report and report.is_file():
        files[QA_REPORT] = report.read_bytes()

    saved = {}
    for name, content in files.items():
        (out / name).write_bytes(content)
        saved[name] = (out / name).relative_to(config.DATA_DIR).as_posix()

    release_id = insert(
        conn, "releases",
        project_id=pid, run_id=run["id"], number=number, sha=sha, deployment_url=run["deployment_url"],
        planning_version=plan_no, tech_spec_version=spec_no, qa_summary=(qa or {}).get("summary"),
        files=saved, notes="; ".join(notes) or None,
    )
    return fetch_one(conn, "select * from releases where id = ?", (release_id,))


def body(release: dict) -> str:
    """GitHub 릴리스 본문과 Notion 페이지가 같이 쓰는 내용 줄."""
    lines = [
        f"- 배포 주소: {release['deployment_url'] or '-'}",
        f"- 커밋: `{(release['sha'] or '')[:12]}`",
        f"- 기획서: 확정 v{release['planning_version']}" if release["planning_version"] else "- 기획서: -",
        f"- API 명세서: v{release['tech_spec_version']}" if release["tech_spec_version"] else "- API 명세서: -",
        f"- QA: {release['qa_summary']}" if release["qa_summary"] else "- QA: 결과 없음",
    ]
    if release["notes"]:
        lines.append(f"- 참고: {release['notes']}")
    if release["files"]:
        lines.append("- 첨부: " + ", ".join(release["files"]))
    return "\n".join(lines)


def github_url(project: dict, number: int) -> str | None:
    """프로젝트 저장소의 릴리스 주소. 저장소가 없거나 GitHub에 올리지 않는 설정이면 None."""
    if not config.PUBLISH_BRANCHES or not project["repository"]:
        return None
    return f"https://github.com/{project['repository']}/releases/tag/{tag(number)}"


def publish_github(project_id: int, run_id: int) -> dict | None:
    """배포 기록으로 GitHub 릴리스를 만든다 (DB 작업 밖에서 부른다). 만든(또는 이미 있던) 릴리스의 주소와 오류를 돌려준다.

    프로젝트 저장소가 없거나 GitHub에 올리지 않는 설정이면 아무것도 안 한다.
    공용 저장소(DEPLOY_REPOSITORY)는 여러 프로젝트가 같이 써서 태그 v1이 겹치므로 만들지 않는다.
    """
    from integrations import github

    with get_connection() as conn:
        release = fetch_one(conn, "select * from releases where run_id = ?", (run_id,))
        project = fetch_one(conn, "select * from projects where id = ?", (project_id,))
    if release is None or not github_url(project, release["number"]) or not release["sha"]:
        return None
    url = error = None
    try:
        made = github.create_release(
            project["repository"], tag(release["number"]), release["sha"],
            f"배포 {tag(release['number'])}", f"Orbit 실행 {run_id}의 배포 기록입니다.\n\n" + body(release),
        )
        url = made["html_url"]
        for name, rel in (release["files"] or {}).items():
            path = config.DATA_DIR / rel
            if path.is_file():
                github.upload_release_asset(made, asset_name(name), path.read_bytes(), label=name)
    except Exception as e:
        log.exception("GitHub 릴리스를 만들지 못했습니다: project=%s run=%s", project_id, run_id)
        error = str(e)[:500]
    with get_connection() as conn:
        update(conn, "releases", release["id"], github_url=url, github_error=error)
    return {"number": release["number"], "url": url, "error": error}
