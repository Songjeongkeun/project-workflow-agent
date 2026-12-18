"""A03 개발: 옆 폴더 code_agent(팀원 코드)를 Orbit의 developer(ctx) 약속(agents/schemas.py)에 맞춰 부른다.

code_agent 순서: 기술 명세 -> 작업 계획(쓸 수 있는 파일 범위) -> 코드 작성.
- 작업 계획은 사람 확인 없이 바로 쓴다. 계획 밖 파일은 code_agent가 쓰기를 거부하고, 그 기록을 G3에 넘긴다.
- 같은 실행 안에서 다시 개발하면(반려, 실패한 완료 조건, 개발 담당 요청) 처음부터 다시 쓰지 않고
  revise_code로 있는 코드에서 고칠 곳만 고친다. 새 파일은 만들 수 없어서, 아무 파일도 못 고치면 실패로 돌려준다.
- 코드는 프로젝트 작업 공간(data/projects/저장소 이름, 저장소가 없으면 data/projects/p{id})에 쓰고 git으로 커밋해 후보 버전을 만든다.
- 모델은 ANTHROPIC_API_KEY로 Claude를 쓴다.
"""

import json
import re
import sys
from datetime import datetime
from pathlib import Path

import config
from agents import api_spec_doc
from workspace_server import gitops
from workspace_server.guards import workspace_dir

AGENT_DIR = Path(__file__).resolve().parent / "code_agent"
STATE_DIR = config.DATA_DIR / "code_agent"

sys.path.append(str(AGENT_DIR))
from code_generator import plan_work, revise_code, write_code # noqa: E402
from spec_generator import generate_tech_spec   # noqa: E402
from extractor import ExtractionError   # noqa: E402
from readers import load_screen_plan   # noqa: E402

# A02(a02_designer._text_dir)가 Figma 화면마다 뽑아 둔 디자인 텍스트. 프로젝트별 p{번호}_UI 폴더
DESIGN_TEXT_DIR = config.DATA_DIR / "design_agent" / "design_context"
# Figma 디자인 텍스트를 읽는 법. 그 안의 이미지 주소는 Figma 앱 안에서만 열리거나 곧 만료되고, 참고 코드는 React+Tailwind 형식이다
DESIGN_TEXT_NOTE = (
    "[디자인 텍스트 사용 안내]\n"
    "- 이미지·에셋 주소(localhost, figma.com/api/mcp/asset 등)는 배포 뒤 열리지 않으니 코드에 쓰지 않는다. "
    "그 자리는 CSS 도형·배경색이나 빈 자리 표시로 채운다.\n"
    "- 참고 코드는 그대로 옮기지 말고 <tech_stack>에 맞게 다시 쓴다 (Tailwind가 없으면 클래스 대신 CSS로). "
    "문구·배치·색·크기만 따른다.\n"
    "- 참고 코드의 absolute와 left/top px 좌표는 Figma 캔버스 기준이라 그대로 쓰지 않는다. "
    "같은 순서·간격·정렬을 flex나 grid로 만들고, 창 너비가 바뀌어도 깨지지 않게 한다."
)

APP_PORT = 8000 # 컨테이너 안 서비스 포트
DATA_DIR = "/app/data"  # 컨테이너 안 데이터 폴더. 볼륨으로 붙여 재배포(컨테이너 교체) 뒤에도 남긴다

# 모든 생성 프로젝트가 지킬 Orbit 실행 계약
ORBIT_CONTRACT = f"""Orbit 실행 계약 (기획서의 실행 방법과 다르면 이것을 우선한다.)
1. 저장소 최상위 Dockerfile 하나로 서비스 전체(서버와 화면)를 빌드한다. 화면 빌드가 필요하면 다단계 빌드로 같은 이미지에 넣는다.
2. 컨테이너 안에서 서버는 0.0.0.0:{APP_PORT}에서 듣고, `/`에 화면을, API도 같은 서버가 제공한다.
3. GET /health는 200과 {{"status": "ok"}}를, GET /version은 {{"sha": 환경 변수 GIT_SHA 값}}을 돌려준다.
4. docker-compose.yml은 Orbit이 만든다. 작업 계획에 넣거나 직접 쓰지 않는다. 
5. 외부 DB 없이 SQLite 파일을 쓴다. 컨테이너 안에서 DB 파일은 {DATA_DIR} 폴더 아래에 둔다 (Dockerfile에서 이 폴더를 만들고 앱이 쓸 수 있게 한다).
   Orbit이 이 폴더를 볼륨으로 붙이므로 다시 배포해도 데이터가 남는다. 테스트에서는 임시 경로를 쓸 수 있게 경로를 환경 변수로 바꿀 수 있게 한다.
   비밀 값은 환경 변수로 읽되, 없어도 기본값으로 동작한다.
6. 저장소 최상위 requirements.txt에 실행과 테스트에 필요한 Python 패키지(pytest 포함)를 모두 적는다.
7. 테스트는 저장소 최상위에서 `python -m pytest`로, 네트워크 없이 통과해야 한다.
8. 화면 HTML의 <head>에 탭 아이콘을 지정한다 (예: <link rel="icon" href="data:,">). 없으면 브라우저가 /favicon.ico를 요청해 404가 난다.
"""

# 실행 계약을 지키려면 필요한 파일.
DEPLOY_FILES = {
    "Dockerfile": f"서비스 전체를 빌드하는 이미지. 0.0.0.0:{APP_PORT}에서 실행 (Orbit 실행 계약 1~3)",
    ".dockerignore": "이미지에 넣지 않을 파일 (.git, node_modules, __pycache__, .orbit 등)",
    "requirements.txt": "실행.테스트에 필요한 Python 패키지, pytest 포함(Orbit 실행 계약 6)"
}

# 배포(deploy_local)가 쓰는 파일. ORBIT_PORT와 GIT_SHA는 배포할 때 Orbit이 넘긴다.
# data 볼륨: 배포할 때마다 컨테이너를 새로 만들므로, DB가 든 폴더를 이름 있는 볼륨에 둬야 예약 같은 데이터가 남는다.
# 볼륨 이름은 compose 프로젝트(orbit-test-p{번호})마다 따로라 프로젝트끼리 섞이지 않는다. QA(orbit-qa-p{번호})와도 따로다.
COMPOSE = f"""# Orbit이 만든 파일입니다 (A03). 직접 고치지 마세요.
services:
    app:
        build: .
        ports:
            - "${{ORBIT_PORT}}:{APP_PORT}"
        environment:
            GIT_SHA: ${{GIT_SHA}}
        volumes:
            - data:{DATA_DIR}
        restart: unless-stopped
volumes:
    data:
"""

def _criteria(ctx: dict) -> list[dict]:
    """Orbit 완료 조건 -> code_agent 모양. ID는 Orbit 것을 그대로 사용"""

    return [
        {"id": c["id"], "feature_id": c.get("feature_id"), "text": c.get("condition") or ""}
        for c in ctx["criteria"] if c.get("id")
    ]

def _stack(planning: dict) -> str:
    """기획서의 사용 기술 표 (planning_agent는 기술 이름을 'choice'에 담는다.)"""

    rows = (planning.get("release_scope") or {}).get("tech_stack") or []
    lines = []
    for r in rows:
        if r.get("choice"):
            why = f" -{r['reason']}" if r.get("reason") else ""
            lines.append(f"{r.get('area') or '기술'}: {r['choice']}{why}")
    return "\n".join(lines) or config.A03_DEFAULT_STACK

def _contract(planning: dict, feedback: list[str]) -> str:
    """실행 계약: Orbit 계약 + 기획서의 실행 방법. 반려 의견이나 실패한 완료 조건이 있으면 뒤에 붙여 모델이 수정"""
    contract = (planning.get("release_scope") or {}).get("access_install_and_run")
    parts = [ORBIT_CONTRACT]
    if contract:
        parts.append("기획서의 실행 방법:\n" + (json.dumps(contract, ensure_ascii=False) if isinstance(contract, (dict, list)) else str(contract)))
    if feedback:
        parts.append("이번에 고쳐야 할 것 (승인 반려 의견, 실패한 완료 조건):\n" + "\n".join(f"- {f}" for f in feedback))
    return "\n\n".join(parts)

def _commit(root: Path, run_id: int) -> str:
    """작업 공간을 커밋하고 그 SHA를 돌려준다. 바뀐 것이 없으면 지금 커밋을 그대로 사용"""
    gitops.ensure_repo(root)
    gitops.git(root, "add", "-A")
    if gitops.git(root, "status", "--porcelain"):
        gitops.git(root, "-c", "user.name=Orbit A03", "-c", "user.email=a03@orbit.local", "commit", "-m", f"A03 실행 {run_id}")
    return gitops.git(root, "rev-parse", "HEAD")

def api_pdf_path(project_id: int) -> Path:
    """프로젝트의 최신 API 명세서 PDF. Notion 기술 명세 페이지에 붙인다 (notify._publish_notion)."""
    return STATE_DIR / "outputs" / f"p{project_id}_api_spec.pdf"


def _write_api_pdf(root: Path, project_id: int, spec: dict, notes: list[str]) -> None:
    """기술 명세로 API 명세서 PDF를 만들어 작업 공간 docs/에 넣는다 (커밋 전에 불러 코드와 같은 커밋에 들어간다).
    늘 같은 경로를 덮어써 최신 것 하나만 남는다. 만들지 못해도 A03은 멈추지 않는다."""
    try:
        pdf = api_spec_doc.render_pdf(spec)
    except Exception as e:
        notes.append(f"API 명세서 PDF를 만들지 못함: {str(e)[:80]}")
        return
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs" / api_spec_doc.FILENAME).write_bytes(pdf)
    api_pdf_path(project_id).parent.mkdir(parents=True, exist_ok=True)
    api_pdf_path(project_id).write_bytes(pdf)


def _save(run_id: int, name: str, data) -> None:
    folder = STATE_DIR / f"run{run_id}"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(json.dumps(data ,ensure_ascii=False, indent=2), encoding="utf-8")

# 계획 모델이 가끔 "용도: 사용하지 않음"처럼 만들 필요 없는 파일을 계획에 넣는다. 용도가 이 말뿐일 때만 뺀다
UNUSED_PURPOSE = re.compile(r"(사용하지 않음|사용 안 ?함|쓰지 않음|미사용|불필요|필요 없음)\.?")
# 내용이 없어도 되는 파일. 코드 모델이 건너뛰면 Orbit이 빈 파일로 만든다
EMPTY_OK = {"__init__.py"}


def _drop_unused_files(work_plan: dict) -> list[str]:
    """작업 계획에서 용도가 '사용하지 않음'뿐인 파일을 뺀다. 뺀 경로 목록을 반환"""
    dropped = []
    for task in work_plan["tasks"]:
        keep = []
        for f in task["files"]:
            if UNUSED_PURPOSE.fullmatch((f.get("purpose") or "").strip()):
                dropped.append(f["path"])
            else:
                keep.append(f)
        task["files"] = keep
    return dropped


def _fill_empty_files(root: Path, report: dict) -> list[str]:
    """빠진 파일 중 빈 파일이어도 되는 것(__init__.py)을 만들고 report에서 뺀다. 만든 경로 목록을 반환"""
    made = []
    for p in report["missing_files"]:
        path = (root / p).resolve()
        if Path(p).name in EMPTY_OK and path.is_relative_to(root.resolve()):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")
            made.append(p)
    report["missing_files"] = [p for p in report["missing_files"] if p not in made]
    report["written_files"] = sorted({*report["written_files"], *made})
    return made


def _brief(entry: dict) -> dict:
    """도구 호출 기록 한 줄을 줄인다. 파일 내용은 남기지 않고 길이만 남긴다 (읽은 내용, 쓴 내용 모두)."""
    args = entry.get("arguments") or {}
    result = str(entry.get("result") or "")
    item = {"tool": entry.get("tool"), "ok": entry.get("ok")}
    if args.get("path"):
        item["path"] = args["path"]
    if entry.get("tool") == "write_file":
        item["chars"] = len(args.get("content") or "")
    if entry.get("tool") in ("read_file", "list_files"):
        item["result_chars"] = len(result)
    else:
        item["result"] = result[-500:]  # 쓰기 결과 문장, 테스트 출력의 끝
    return item


def _write_code(run_id: int, name: str, work_plan: dict, spec: dict, planning: dict, root: Path, common: dict):
    """write_code를 부르고 도구 호출 기록과 모델의 최종 응답을 남긴다 (실패해도 남긴다).
    {name}_trace.json: 어떤 파일을 읽고 썼는지 순서대로, {name}_result.json: 모델의 요약·작업별 완료 여부·남은 질문"""
    trace: list[dict] = []
    code_result = None
    try:
        code_result, report = write_code(work_plan, spec, planning, str(root), trace=trace, **common)
    finally:
        _save(run_id, f"{name}_trace.json", [_brief(e) for e in trace])
        _save(run_id, f"{name}_result.json", code_result)
    return code_result, report


def _rest_plan(work_plan: dict, paths: list[str]) -> dict:
    """작업 계획에서 paths 파일만 남긴다 (파일이 남지 않은 작업은 뺀다). 남은 파일을 마저 쓰게 할 때 쓴다."""
    keep = set(paths)
    tasks = [{**t, "files": [f for f in t["files"] if f["path"].removeprefix("./") in keep]} for t in work_plan["tasks"]]
    return {**work_plan, "tasks": [t for t in tasks if t["files"]]}


def _rest_contract(contract: str, missing: list[str], stale: list[str]) -> str:
    """두 번째 코드 작성에 붙이는 안내: 무엇이 남았고, 이미 쓴 파일은 읽어서 맞추라고."""
    lines = ["이번 작업 (앞선 코드 작성에서 남은 파일):"]
    if missing:
        lines.append("- 아직 없는 파일: " + ", ".join(missing))
    if stale:
        lines.append("- 예전 코드가 그대로 남은 파일 (이번 명세에 맞게 다시 써야 함): " + ", ".join(stale))
    lines.append("- 다른 파일은 이미 이번 명세대로 썼다. 필요하면 read_file로 읽고 이름·경로·API를 그대로 맞춘다.")
    lines.append("- 위 파일을 모두 write_file로 쓴 뒤에 최종 응답한다.")
    return (contract or "") + "\n\n" + "\n".join(lines)


def _merge_reports(root: Path, first: dict, second: dict) -> dict:
    """첫 코드 작성 보고서에 남은 파일을 마저 쓴 결과를 합친다. 빠진 파일은 작업 공간을 다시 보고 정한다."""
    planned = first["planned_files"]
    found = lambda ids: any(  # noqa: E731
        any(i in (root / p).read_text(encoding="utf-8", errors="ignore") for i in ids)
        for p in planned if (root / p).is_file()
    )
    return {
        **first,
        "written_files": sorted({*first["written_files"], *second["written_files"]}),
        "missing_files": [p for p in planned if not (root / p).is_file()],
        "scope_violations": sorted({*first["scope_violations"], *second["scope_violations"]}),
        "ac_not_referenced": [a for a in first["ac_not_referenced"] if not found((a, a.replace("-", "_")))],
        "entry_warnings": second.get("entry_warnings", first.get("entry_warnings", [])),
        "tests": second.get("tests", first.get("tests")),
    }


def _stale_files(root: Path, report: dict) -> list[str]:
    """계획에 있고 작업 공간에 있지만 이번에 쓰지 않은 파일 = 지난 커밋의 예전 코드가 그대로 남은 파일."""
    written, missing = set(report["written_files"]), set(report["missing_files"])
    return [p for p in report["planned_files"] if p not in written and p not in missing and (root / p).is_file()]


def _add_deploy_files(work_plan: dict) -> list[str]:
    """게획에 없는 배포 필수 파일을 첫 작업에 넣는다 (계획이 있어야 code_agent가 사용 가능). 넣은 경로 목록을 반환"""
    planned = {f["path"].removeprefix("./") for t in work_plan["tasks"] for f in t["files"]}
    added = [p for p in DEPLOY_FILES if p not in planned]
    work_plan["tasks"][0]["files"] += [{"path": p, "action": "create", "purpose": DEPLOY_FILES[p]} for p in added]
    return added

# 나중에 통일 시킬 부분
def _with_release_flag(planning: dict) -> dict:
    """출시 포함 여부를 code_agent가 보는 included_in_release로 맞춘다.
    planning_agent는 이미 included_in_release를 쓰므로 그 값을 그대로 두고, 예전 이름(included)만 있을 때 옮긴다"""
    rs = planning.get("release_scope") or {}
    feats = [{**f, "included_in_release": f["included_in_release"] if "included_in_release" in f else f.get("included", True)}
             for f in rs.get("features") or []]
    return {**planning, "release_scope": {**rs, "features": feats}}

ORBIT_SPEC_KEYS = ("planned_paths", "work_plan", "spec_problems", "base_sha", "revisions")  # Orbit이 명세에 덧붙이는 값


def _spec_only(previous: dict) -> dict:
    """지난 tech_spec에서 Orbit이 덧붙인 값을 뺀 기술 명세"""
    return {k: v for k, v in previous.items() if k not in ORBIT_SPEC_KEYS}


def _revision(feedback: list[str], code_result: dict, report: dict) -> dict:
    """반려 뒤 수정 한 번의 기록. 수정할 때는 명세를 다시 만들지 않으므로, 명세서(Notion·PDF)에 이 기록을 덧붙여
    명세 본문과 실제 코드가 달라졌을 수 있음을 알린다. 요청은 줄마다 첫 줄만 300자까지 남긴다."""
    return {
        "at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "requests": [f.splitlines()[0][:300] for f in feedback if f.strip()],
        "changed_files": report["changed_files"],
        "summary": code_result.get("summary") or "",
    }


WRITE_PERMISSION = "[쓰기 권한 필요]"  # 모델이 없는 파일이 필요할 때 unresolved 앞에 흔히 붙이는 표시
PATH_LIKE = re.compile(r"[A-Za-z0-9_./-]*[A-Za-z0-9_-]\.[A-Za-z0-9]+")


NEW_FILE_TYPES = {".css", ".scss", ".js", ".jsx", ".mjs", ".ts", ".tsx", ".py", ".html", ".json", ".svg"}
MAX_NEW_FILES = 5
SKIP_FOLDERS = {"node_modules", "dist", "build", "__pycache__"}  # 빌드 결과·패키지 폴더에는 만들지 않는다


def _make_requested_files(root: Path, unresolved: list[str]) -> list[str]:
    """모델이 unresolved에 적은 경로 중 아직 없는 파일을 빈 파일로 만든다. 만든 경로 목록을 돌려준다.
    작업 공간 안, 이미 있는 맨 위 폴더(frontend/, backend/ 등) 아래의 코드·스타일 파일만 만든다.
    배포 설정(Dockerfile, compose 등)과 숨김 폴더는 만들지 않는다."""
    made = []
    base = root.resolve()
    for text in unresolved:
        for path in PATH_LIKE.findall(text or ""):
            parts = path.split("/")
            if len(made) >= MAX_NEW_FILES or path in made or len(parts) < 2 or path.startswith("/"):
                continue
            if any(not part or part.startswith(".") or part in SKIP_FOLDERS for part in parts):
                continue
            f = root / path
            if Path(path).suffix.lower() not in NEW_FILE_TYPES or f.name in DEPLOY_FILES or f.exists():
                continue
            if not (root / parts[0]).is_dir() or not f.resolve().is_relative_to(base):
                continue
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"")
            made.append(path)
    return made


def _first_sentence(text: str, limit: int = 120) -> str:
    """글의 첫 문장(첫 줄). 길면 limit자에서 자른다"""
    line = text.strip().splitlines()[0] if text.strip() else ""
    m = re.search(r"[.!?。](\s|$)", line)
    line = line[: m.end()].strip() if m else line
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _no_change_reason(unresolved: list[str], summary: str) -> str:
    """수정했는데 고친 파일이 없을 때의 실패 이유.
    첫 줄은 사람이 바로 알아볼 짧은 이유, 빈 줄 뒤에는 모델이 남긴 글 전체 (대화 화면은 빈 줄 뒤를 접어서 보여 준다)"""
    items = [u.strip() for u in unresolved if u and u.strip()]
    need = [u for u in items if u.startswith(WRITE_PERMISSION)]
    if need:
        paths = []
        for u in need:
            for path in PATH_LIKE.findall(_first_sentence(u[len(WRITE_PERMISSION):], 400)):
                if path not in paths:
                    paths.append(path)
        short = ("계획에 없는 파일을 고쳐야 해서 멈췄습니다: " + ", ".join(paths)) if paths else \
            "계획에 없는 파일을 고쳐야 해서 멈췄습니다: " + _first_sentence(need[0][len(WRITE_PERMISSION):])
    elif items:
        short = _first_sentence(items[0]) + (f" 외 {len(items) - 1}건" if len(items) > 1 else "")
    else:
        short = _first_sentence(summary) or "이유를 남기지 않았습니다."
    head = f"수정 요청을 받았지만 고친 파일이 없습니다. {short}"
    detail = "\n".join(f"- {u}" for u in items) or summary.strip()
    return f"{head}\n\n{detail}" if detail and detail != short else head


def _revise(ctx: dict, root: Path, previous: dict, planning: dict, feedback: list[str], common: dict, base_sha, notes: list[str]) -> dict:
    """반려 의견, 실패한 완료 조건, 개발 담당 요청을 수정 요청으로 넘겨 있는 코드에서 고칠 곳만 고친다."""
    run_id = ctx["run_id"]
    request = "\n".join(f"- {f}" for f in feedback)
    # 고칠 것은 수정 요청으로 따로 주므로 실행 계약에는 붙이지 않는다
    common = {**common, "execution_contract": _contract(planning, [])}
    code_result, report = revise_code(request, _spec_only(previous), planning, str(root), **common)
    _save(run_id, "revise_report.json", {"request": request, "result": code_result, "report": report})

    # 수정은 지금 있는 파일만 고칠 수 있다. 모델이 새 파일이 필요하다며 아무것도 못 고쳤으면
    # 그 파일을 빈 파일로 만들어 두고 한 번만 다시 고친다
    made = _make_requested_files(root, code_result.get("unresolved") or []) if not report["changed_files"] else []
    if made:
        retry = request + "\n- 필요하다고 한 새 파일을 빈 파일로 만들어 두었습니다. 이제 쓸 수 있습니다: " + ", ".join(made)
        code_result, report = revise_code(retry, _spec_only(previous), planning, str(root), **common)
        _save(run_id, "revise_report_retry.json", {"request": retry, "result": code_result, "report": report})
        # 내용을 쓰지 않은 빈 파일은 지운다
        for path in made:
            f = root / path
            if f.exists() and not f.read_bytes():
                f.unlink()
        report = {**report, "changed_files": [c for c in report["changed_files"] if (root / c).exists()]}
        if report["changed_files"]:
            notes.append(f"새 파일 {len(made)}개를 만들고 다시 수정")

    unresolved = code_result.get("unresolved") or []
    if not report["changed_files"]:
        raise Exception(_no_change_reason(unresolved, code_result.get("summary") or ""))

    # 배포 설정은 고정 틀로 Orbit이 쓴다 (수정 중에 바뀌었어도 되돌린다)
    (root / "docker-compose.yml").write_text(COMPOSE, encoding="utf-8", newline="\n")
    notes.append("고칠 곳만 수정")
    revisions = [*(previous.get("revisions") or []), _revision(feedback, code_result, report)]
    _write_api_pdf(root, ctx["project_id"], {**_spec_only(previous), "revisions": revisions}, notes)
    sha = _commit(root, run_id)

    out_of_plan = [{"path": p, "reason": "지금 있는 파일만 고칠 수 있어 쓰지 않았습니다."} for p in report["scope_violations"]]
    if report["entry_warnings"]:
        notes.append(f"실행 안내 경고 {len(report['entry_warnings'])}개")
    summary = f"파일 {len(report['changed_files'])}개 수정, 후보 {sha[:12]} ({', '.join(notes)})"
    if unresolved:
        summary += " / 남은 질문: " + "; ".join(unresolved)
    tech_spec = {**previous, "base_sha": previous.get("base_sha", base_sha), "revisions": revisions}
    return {"tech_spec": tech_spec, "candidate_sha": sha, "out_of_plan": out_of_plan, "summary": summary}


def _screen_plan(ctx: dict) -> str | None:
    """화면 계획 JSON(구조) 뒤에 A02가 뽑은 화면별 디자인 텍스트(문구·배치)를 붙인다. 텍스트가 없으면 JSON만."""
    if not ctx.get("screen_plan"):
        return None
    plan = json.dumps(ctx["screen_plan"], ensure_ascii=False)
    folder = DESIGN_TEXT_DIR / f"p{ctx['project_id']}_UI"
    try:
        return plan + "\n\n" + load_screen_plan(design_dir=str(folder)) + "\n\n" + DESIGN_TEXT_NOTE
    except ExtractionError:
        return plan


def develop(ctx: dict) -> dict:
    pid, run_id = ctx["project_id"], ctx["run_id"]
    planning = _with_release_flag(ctx["planning"])
    criteria = _criteria(ctx)
    stack = _stack(planning)
    contract = _contract(planning, ctx.get("feedback") or [])
    screen_plan = _screen_plan(ctx)
    common =dict(acceptance_criteria=criteria or None, screen_plan=screen_plan, tech_stack=stack, execution_contract=contract)

    notes = []
    root = workspace_dir(pid)
    gitops.ensure_repo(root)
    try:
        base_sha = gitops.git(root, "rev-parse", "HEAD")
    except Exception:
        base_sha = None

    # 지난 A03이 실패하며 남긴 커밋 안 된 변경은 버리고 마지막 커밋에서 시작한다 (.orbit 같은 무시 파일은 남긴다)
    leftover = gitops.git(root, "status", "--porcelain").splitlines()
    if leftover:
        if base_sha:
            gitops.git(root, "reset", "--hard", "HEAD")
        gitops.git(root, "clean", "-fd")
        notes.append(f"지난 실패의 커밋 안 된 변경 {len(leftover)}개를 되돌림")

    previous = ctx.get("tech_spec") or {}
    feedback = ctx.get("feedback") or []
    if ctx.get("candidate_sha") and previous.get("work_plan") and feedback:
        # 같은 실행 안에서 고칠 것이 있어 다시 개발: 있는 코드에서 고칠 곳만 고친다
        return _revise(ctx, root, previous, planning, feedback, common, base_sha, notes)
    reuse = bool(ctx.get("candidate_sha") and previous.get("work_plan"))
    if reuse:
        # 같은 실행 안에서 고칠 것 없이 다시 개발(다시 시도): 명세와 작업 계획을 그대로 쓰고 코드를 다시 쓴다.
        # 계획을 새로 세우면 파일 이름이 바뀌어, 이미 있는 파일과 새 이름의 파일이 엇갈린다
        spec = _spec_only(previous)
        spec_problems = previous.get("spec_problems") or []
        work_plan = previous["work_plan"]
        notes.append("지난 명세와 작업 계획으로 수정")
    else:
        # 1) 기술 명세. 지난 명세를 주어 API 데이터 이름이 바뀌지 않게 한다
        spec, spec_problems = generate_tech_spec(planning, previous=ctx.get("tech_spec"), **common)
        _save(run_id, "tech_spec.json", spec)

        # 2) 작업 계획. 계획 자체가 잘못되면 코드를 쓰지 않고 실패로 반환
        work_plan, plan_problems = plan_work(spec, planning, **common)
        _save(run_id, "work_plan.json", work_plan)
        if plan_problems:
            raise Exception("작업 계획 검증 실패: " + "; ".join(plan_problems))
    dropped = _drop_unused_files(work_plan)
    if dropped:
        notes.append("계획에서 쓰지 않는 파일 뺌: " + ", ".join(dropped))
    added = _add_deploy_files(work_plan)
    _save(run_id, "work_plan.json", work_plan)

    # 3) 코드 작성. 작업 계획의 파일만 쓸 수 있다.
    code_result, report = _write_code(run_id, "code", work_plan, spec, planning, root, common)
    made = _fill_empty_files(root, report)
    # 모델이 계획한 파일을 다 쓰기 전에 끝내는 일이 있다. 빠진 파일과, 새로 만드는 실행에서 예전 코드가 그대로 남은 파일만
    # 남긴 작업 계획으로 한 번 더 쓰게 한다 (지난 명세를 그대로 쓰는 다시 시도는 예전 코드가 같은 계획의 것이라 빠진 파일만)
    missing = report["missing_files"]
    stale = [] if reuse else _stale_files(root, report)
    if missing or stale:
        rest = _rest_plan(work_plan, missing + stale)
        second_common = {**common, "execution_contract": _rest_contract(common.get("execution_contract"), missing, stale)}
        _, second = _write_code(run_id, "code_rest", rest, spec, planning, root, second_common)
        report = _merge_reports(root, report, second)
        made += _fill_empty_files(root, report)
        filled = [p for p in missing + stale if p in second["written_files"]]
        if filled:
            notes.append(f"남은 파일 {len(filled)}개를 다시 써서 채움")
        left = [p for p in stale if p not in second["written_files"]]
        if left:
            notes.append("예전 코드 그대로 둔 파일: " + ", ".join(left))
    if made:
        notes.append("빈 파일을 Orbit이 만듦: " + ", ".join(made))
    _save(run_id, "report.json", report)
    if report["missing_files"]:
        raise Exception("계획한 파일을 다 만들지 못했습니다: " + ", ".join(report["missing_files"]))

    # 배포 설정은 고정 틀로 Orbit이 사용
    (root / "docker-compose.yml").write_text(COMPOSE, encoding="utf-8", newline="\n")
    _write_api_pdf(root, pid, spec, notes)  # docs/API_명세서.pdf

    # 4) 커밋 -> 후보 버전
    sha = _commit(root, run_id)

    planned = report["planned_files"]
    tech_spec = {**spec, "planned_paths": planned, "work_plan": work_plan, "spec_problems": spec_problems, "base_sha": base_sha}
    out_of_plan = [{"path": p, "reason": "작업 계획 밖이라 쓰지 않습니다."} for p in report["scope_violations"]]

    if report["ac_not_referenced"]:
        notes.append(f"코드에서 찾지 못한 완료 조건 {len(report['ac_not_referenced'])}개")
    if report["entry_warnings"]:
        notes.append(f"실행 안내 경고 {len(report['entry_warnings'])}개")
    if added:
        notes.append("계획에 배포 파일 추가: " + ", ".join(added))
    summary = f"파일 {len(report['written_files'])}개 작성, 후보 {sha[:12]}" + (f" ({', '.join(notes)})" if notes else "")
    return {"tech_spec": tech_spec, "candidate_sha": sha, "out_of_plan": out_of_plan, "summary": summary}