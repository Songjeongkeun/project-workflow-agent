"""A06 QA: 옆 폴더 qa_agent(팀원 코드)를 Orbit의 qa(ctx, sha) 약속(agents/schemas.py)에 맞춰 부른다.

순서 (A04 통과 → A06 → G4)
1. A04가 통과시킨 커밋(tested_sha)을 QA 전용 폴더에 꺼내 QA 전용 Docker 환경으로 띄운다.
   프로젝트 이름 orbit-qa-p{id}, 포트 QA_PORT_BASE + 프로젝트 번호. 배포 환경(orbit-test-p{id})과 따로다.
2. qa_phase1.py를 별도 프로세스로 불러 1차 탐색(주소만 보고 Codex + Playwright로 써 본다)과 PDF 보고서를 만든다.
   qa_agent의 2차 요구사항 검증은 A04 테스트 에이전트(완료 조건 검사)와 겹쳐서 쓰지 않는다.
   팀원 코드가 schemas 같은 흔한 모듈 이름을 쓰므로 Orbit 프로세스에 섞지 않는다.
3. FAIL 판정마다 프로젝트 저장소에 GitHub 이슈를 하나씩 남긴다. 본문의 기록 ID로 같은 결함은 한 번만 올린다.
4. 서버에 osv-scanner가 있으면 잠금 파일의 알려진 취약 의존성도 검사한다 (없으면 not_run).
5. qa_security_tests.py를 별도 프로세스로 불러 정적(Semgrep + Codex)·동적(Codex + Playwright) 보안 검사를 하고, 보고서에 더한다.
   동적 검사는 잘못된 값을 넣어 보므로 탐색과 의존성 검사가 끝난 뒤에 한다. 이 검사가 멈춰도 QA는 "오류"로 적고 계속한다.
6. QA 환경을 내린다.

결함이 있어도 예외를 던지지 않는다. 결함이 있으면 실행은 개발 담당의 QA 결함 확인에서 멈추고(controller.review_qa),
개발 담당이 고칠 결함을 골라 A03으로 보내거나 고치지 않고 G4로 넘긴다. 결함이 없으면 바로 G4로 간다.
QA 도구 자체가 실패하면 예외를 던진다 → 실행이 멈추고 [다시 시도]가 보인다.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import httpx

import config
from integrations import github
from workspace_server import sandbox
from workspace_server.guards import workspace_dir
from workspace_server.server import COMPOSE_ENV, _checkout, _compose_up

QA_DIR = Path(__file__).resolve().parent / "qa_agent"
QA_RUNNER = Path(__file__).resolve().parent / "qa_phase1.py"  # 1차 탐색 + PDF (qa_agent 함수를 부른다)
QA_SECURITY = QA_DIR / "security_test"
QA_SECURITY_RUNNER = Path(__file__).resolve().parent / "qa_security_tests.py"  # 정적·동적 보안 검사
SECURITY_PHASES = (("정적 보안", "static_result.json"), ("동적 보안", "dynamic_result.json"))
PHASES = (("1차 탐색", "exploratory_result.json"), *SECURITY_PHASES)
LOCKFILES = (
    "package-lock.json", "frontend/package-lock.json", "yarn.lock", "frontend/yarn.lock", "pnpm-lock.yaml",
    "requirements.txt", "backend/requirements.txt", "poetry.lock", "uv.lock", "Pipfile.lock",
)
# 버전 범위만 적을 수 있는 Python 목록. 이것은 잠금 파일이 아니라서, 컨테이너에 실제로 설치된 목록을 받으면 그것을 대신 검사한다
PY_REQUIREMENTS = ("requirements.txt", "backend/requirements.txt")
INSTALLED_DIR = ".orbit-qa/installed"  # QA 체크아웃 안에 컨테이너별 설치 목록(requirements.txt)을 쓰는 곳
SECRET = re.compile(r"TOKEN|KEY|SECRET|PASSWORD|CREDENTIAL", re.I)


log = logging.getLogger(__name__)

SECURITY_TEXT = {"pass": "통과", "fail": "취약점 있음", "error": "오류", "not_run": "하지 않음"}


def qa_root(project_id: int, run_id: int) -> Path:
    """이 실행의 QA 결과 폴더 (보고서, 결과 JSON)."""
    return config.DATA_DIR / "qa" / f"p{project_id}" / f"run{run_id}"


# ── QA 환경 ───────────────────────────────────────────────


def _compose_down(folder: Path, project: str, env: dict) -> None:
    """QA 환경을 내린다. 띄울 때와 같은 파일(-f)과 값으로 내려야 같은 서비스를 찾는다."""
    r = subprocess.run(
        ["docker", "compose", *sandbox.COMPOSE_FILE, "-p", project, "down", "-v", "--remove-orphans"],
        cwd=folder, env={**COMPOSE_ENV, **env}, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=config.COMMAND_TIMEOUT,
    )
    if r.returncode != 0:
        raise RuntimeError(f"docker compose down 실패: {(r.stderr or r.stdout)[-1000:]}")


def _wait_ready(url: str, seconds: int = 180) -> None:
    """QA 환경이 응답할 때까지 기다린다. 5xx·연결 실패면 다시 본다."""
    end = time.time() + seconds
    last = ""
    while time.time() < end:
        try:
            r = httpx.get(url, timeout=5)
            if r.status_code < 500:
                return
            last = f"HTTP {r.status_code}"
        except httpx.HTTPError as e:
            last = type(e).__name__
        time.sleep(3)
    raise RuntimeError(f"QA 환경({url})이 {seconds}초 안에 응답하지 않았습니다 ({last}).")


# ── qa_agent 부르기 ───────────────────────────────────────


def _qa_env() -> dict:
    """qa_agent 프로세스에 넘길 환경 변수. Orbit의 토큰·키는 넘기지 않는다 (Codex는 자기 로그인을 쓴다)."""
    return {k: v for k, v in os.environ.items() if not SECRET.search(k)} | {"PYTHONIOENCODING": "utf-8"}


def _run_qa(name: str, url: str, out: Path) -> Path:
    """1차 탐색과 PDF를 만든다. 이번 검사의 결과 폴더(runs/...)를 돌려준다.

    out은 실행·커밋마다 따로 쓰므로, 앞서 같은 커밋의 1차를 끝낸 폴더가 있으면 다시 검사하지 않고 보고서만 만든다
    (예: PDF 만들기에서 실패한 뒤 [다시 시도]).
    """
    runs = out / "runs"
    done = sorted(
        (d for d in runs.glob("*") if (d / "exploratory_result.json").is_file()), key=lambda d: d.stat().st_mtime,
    ) if runs.exists() else []
    run_dir = done[-1] if done else runs / time.strftime("%Y%m%d_%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, "-X", "utf8", str(QA_RUNNER), url, "--program-name", name,
        "--run-dir", str(run_dir), "--output-dir", str(out), "--timeout", str(config.QA_TIMEOUT),
    ]
    try:
        r = subprocess.run(
            cmd, cwd=QA_DIR / "exploratory_test", env=_qa_env(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=config.QA_TIMEOUT + 600,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("QA 검사가 제한 시간 안에 끝나지 않았습니다.") from e
    with (out / "qa_stdout.log").open("a", encoding="utf-8") as f:  # 보고서를 다시 만들 때 탐색 기록을 덮어쓰지 않게 이어 쓴다
        f.write((r.stdout or "") + "\n--- stderr ---\n" + (r.stderr or "") + "\n")
    if r.returncode != 0:
        tail = [line for line in (r.stdout or "").splitlines() if line.strip()][-3:]
        raise RuntimeError("QA 검사 실패: " + (" / ".join(tail) or (r.stderr or "")[-500:]))
    return run_dir


def _report_pdf(out: Path, stdout_log: Path) -> Path | None:
    m = re.search(r"\[QA 완료\] (.+\.pdf)", stdout_log.read_text(encoding="utf-8")) if stdout_log.exists() else None
    if m and Path(m.group(1).strip()).exists():
        return Path(m.group(1).strip())
    pdfs = sorted(out.glob("*.pdf"), key=lambda p: p.stat().st_mtime)
    return pdfs[-1] if pdfs else None


# ── 결함과 이슈 ───────────────────────────────────────────


def _defects(run_dir: Path) -> tuple[list[dict], dict, list[dict]]:
    """FAIL 판정을 결함으로 모은다. 단계별 판정 수와, QA 화면에 보일 모든 판정(checks)도 돌려준다."""
    defects, counts, checks = [], {}, []
    for phase, file in PHASES:
        path = run_dir / file
        if not path.exists():
            continue
        results = json.loads(path.read_text(encoding="utf-8"))["results"]
        counts[phase] = dict(Counter(r["status"] for r in results))
        for r in results:
            checks.append({
                "id": r["id"], "name": r["test_name"], "phase": phase, "status": r["status"],
                "input_action": r.get("input_action", ""), "expected_result": r.get("expected_result", ""),
                "actual_result": r.get("actual_result", ""), "note": r.get("note", ""),
            })
            if r["status"] == "FAIL":
                # 보안 검사의 근거는 파일·주소만 적는다 (근거 원문에는 비밀값이 섞일 수 있고, 이슈는 공개 저장소에도 남는다)
                where = list(dict.fromkeys(e["source"] for e in r.get("evidence") or [] if e.get("source")))
                defects.append({
                    "id": r["id"], "name": r["test_name"], "phase": phase, "note": r.get("note", ""),
                    "body": "\n".join([
                        f"- 검사: {phase} · {r['id']} {r['test_name']}",
                        f"- 입력과 행동: {r.get('input_action', '-')}",
                        f"- 기대 결과: {r.get('expected_result', '-')}",
                        f"- 실제 결과: {r.get('actual_result', '-')}",
                        f"- 비고: {r.get('note', '-')}",
                        *([f"- 확인한 위치: {', '.join(where)}"] if where else []),
                    ]),
                })
    return defects, counts, checks


def _load_qa_security():
    """qa_agent/security_test/qa_security.py를 불러온다.

    그 파일은 schemas, qa_contract를 짧은 이름으로 부른다. design_agent에도 schemas가 있어
    이미 불러온 것이 있으면 잠시 빼 두었다가 되돌린다 (qa_security 안에는 자기 것이 남는다).
    """
    names = ("qa_security", "schemas", "qa_contract")
    saved = {n: sys.modules.pop(n) for n in names if n in sys.modules}
    sys.path.insert(0, str(QA_SECURITY))
    try:
        import qa_security
        return qa_security.build_osv_issue_drafts, qa_security.run_osv_scan
    finally:
        sys.path.remove(str(QA_SECURITY))
        for n in names:
            sys.modules.pop(n, None)
        sys.modules.update(saved)


def _docker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args], env=COMPOSE_ENV, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
    )


def _installed_python(folder: Path, project: str) -> list[str]:
    """띄운 QA 환경의 컨테이너마다 실제로 설치된 Python 패키지 목록(pip freeze)을 받아 체크아웃 안에 쓴다.

    requirements.txt에 범위(fastapi>=0.110)만 있으면 OSV-Scanner가 간접 의존성 버전을 스스로 골라 검사해서,
    실제로 설치되지 않은 옛 버전의 취약점을 결함으로 잡는다. 그래서 설치된 버전을 그대로 검사한다.
    Python이 없는 컨테이너(nginx, node 등)는 건너뛴다. 쓴 목록의 경로(체크아웃 기준)를 돌려준다.
    """
    out = folder / INSTALLED_DIR
    shutil.rmtree(out, ignore_errors=True)
    try:
        ps = _docker("ps", "--filter", f"label=com.docker.compose.project={project}",
                     "--format", '{{.Names}}\t{{.Label "com.docker.compose.service"}}')
    except (OSError, subprocess.TimeoutExpired):
        return []
    written = []
    for line in sorted(ps.stdout.splitlines()) if ps.returncode == 0 else []:
        name, _, service = line.partition("\t")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", service or ""):
            continue
        try:
            freeze = _docker("exec", name, "sh", "-c",
                             "python -m pip freeze 2>/dev/null || python3 -m pip freeze 2>/dev/null || pip freeze")
        except (OSError, subprocess.TimeoutExpired):
            continue
        pins = [x for x in freeze.stdout.splitlines() if "==" in x and not x.startswith(("-", "#"))]
        if freeze.returncode != 0 or not pins:
            continue
        path = out / service / "requirements.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(pins) + "\n", encoding="utf-8")
        written.append(path.relative_to(folder).as_posix())
    return written


def _security(folder: Path, sha: str, project: str) -> tuple[str, list[dict], list[str]]:
    """osv-scanner로 의존성을 검사한다. 상태, 결함(취약 의존성) 목록, 검사를 끝까지 한(pass·fail) 파일.

    Python은 컨테이너에 실제로 설치된 목록을 받으면 그것을 검사하고 requirements.txt는 건너뛴다 (받지 못하면 예전처럼 검사).
    나머지 진짜 잠금 파일(package-lock.json, poetry.lock 등)은 그대로 검사한다.
    """
    if not shutil.which("osv-scanner"):
        return "not_run", [], []
    build_osv_issue_drafts, run_osv_scan = _load_qa_security()

    installed = _installed_python(folder, project)
    files = installed + [p for p in LOCKFILES if (folder / p).is_file() and not (installed and p in PY_REQUIREMENTS)]
    statuses, defects, scanned = [], [], []
    for lockfile in files:
        scan = run_osv_scan(folder, lockfile, timeout_seconds=300)
        statuses.append(scan["status"])
        if scan["status"] in ("pass", "fail"):
            scanned.append(lockfile)
        for d in build_osv_issue_drafts(scan, tested_sha=sha, lockfile=lockfile):
            defects.append({"id": "OSV", "name": d["title"], "phase": "보안", "note": lockfile, "body": d["body"], "title": d["title"]})
    if installed and all(p in scanned for p in installed):
        # 설치 목록 검사가 requirements.txt 검사를 대신했다: 전에 requirements.txt로 연 보안 이슈도 고쳐졌는지 판단할 수 있다
        scanned += [p for p in PY_REQUIREMENTS if (folder / p).is_file()]
    if "error" in statuses:
        return "error", defects, scanned
    if "fail" in statuses:
        return "fail", defects, scanned
    return ("pass" if "pass" in statuses else "not_run"), defects, scanned


def _requirements(planning: dict) -> dict:
    """보안 검사에 넘길 확정 요구사항. 무엇을 만들고 빼기로 했는지, 누가 무엇을 할 수 있는지만 추린다 (팀원 이름·일정 등은 뺀다)."""
    scope = planning.get("release_scope") or {}
    features = [
        {k: f[k] for k in ("name", "behavior_and_value", "done_criteria") if f.get(k)}
        for f in scope.get("features") or [] if f.get("included_in_release", f.get("included", True)) is not False
    ]
    data = {
        "target_users": (planning.get("user_problem") or {}).get("target_users"),
        "features": features,
        "out_of_scope": scope.get("out_of_scope"),
        "access_install_and_run": scope.get("access_install_and_run"),
        "policies": planning.get("policies"),
        "data_rules": planning.get("data_rules"),
    }
    return {k: v for k, v in data.items() if v}


def _security_tests(url: str, folder: Path, run_dir: Path, out: Path, requirements: dict) -> dict[str, dict]:
    """정적·동적 보안 검사를 하고 {"정적 보안": {"status", "reason"}, ...}을 돌려준다. 판정은 run_dir의 JSON에 남는다.

    탐색 결과까지 잃지 않도록, 검사가 멈춰도 예외를 던지지 않고 error로 적는다.
    """
    if not config.QA_SECURITY_TESTS:
        return {phase: {"status": "not_run", "reason": "설정에서 껐습니다."} for phase, _ in SECURITY_PHASES}
    cmd = [
        sys.executable, "-X", "utf8", str(QA_SECURITY_RUNNER), url, "--source", str(folder),
        "--run-dir", str(run_dir), "--timeout", str(config.QA_TIMEOUT),
    ]
    reason = "보안 검사 도구가 결과를 남기지 못했습니다."
    try:
        if requirements:
            path = run_dir / "requirements.json"
            path.write_text(json.dumps(requirements, ensure_ascii=False), encoding="utf-8")
            cmd += ["--requirements", str(path)]
        r = subprocess.run(
            cmd, cwd=QA_SECURITY, env=_qa_env(), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=config.QA_TIMEOUT * 2 + 900,
        )
        (out / "security_stdout.log").write_text((r.stdout or "") + "\n--- stderr ---\n" + (r.stderr or ""), encoding="utf-8")
    except subprocess.TimeoutExpired:
        reason = "보안 검사가 제한 시간 안에 끝나지 않았습니다."
    except OSError as e:
        reason = f"보안 검사를 시작하지 못했습니다 ({type(e).__name__})."
    parts = {}
    for phase, file in SECURITY_PHASES:
        path = run_dir / file
        saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"status": "error", "reason": reason}
        parts[phase] = {"status": saved["status"], "reason": saved["reason"]}
    return parts


def _security_status(parts: dict[str, dict]) -> str:
    """세 보안 검사(의존성·정적·동적)를 합친 상태. 하나라도 하지 않았으면 통과로 적지 않는다."""
    statuses = {p["status"] for p in parts.values()}
    return next((s for s in ("fail", "error", "not_run") if s in statuses), "pass")


def _security_summary(parts: dict[str, dict], counts: dict) -> str:
    """예: "의존성 통과, 정적 실패 1·통과 20·못 함 2, 동적 오류" """
    texts = []
    for phase, part in parts.items():
        n = counts.get(phase) or {}
        text = SECURITY_TEXT[part["status"]]
        if phase != "의존성" and part["status"] in ("pass", "fail"):
            text = "·".join(f"{label} {n[k]}" for k, label in (("FAIL", "실패"), ("PASS", "통과"), ("NOT_TESTED", "못 함")) if n.get(k))
        texts.append(f"{phase.removesuffix(' 보안')} {text}")
    return ", ".join(texts)


CHECKLIST_ID = re.compile(r"(EXP|REQ|SAST|DAST)-\d{2}-\d{2}")  # 고정 체크리스트의 검사 ID (REQ-ADD-…는 QA가 그때그때 더한 항목)


def _marker_prefix(project_id: int) -> str:
    return f"orbit-qa:p{project_id}:"


def _marker(project_id: int, d: dict) -> str:
    """이슈 본문 끝에 남기는 표시. 커밋이 바뀌어도 같은 결함이면 같은 표시가 되어 같은 이슈를 쓴다."""
    if d["id"] == "OSV":
        return f"{_marker_prefix(project_id)}OSV:{d['note']}:{d['name'][:60]}"
    if CHECKLIST_ID.fullmatch(d["id"]):
        return f"{_marker_prefix(project_id)}{d['id']}"
    return f"{_marker_prefix(project_id)}{d['id']}:{d['name'][:60]}"


def _fixed(key: str, passed: set[str], scanned: list[str]) -> bool:
    """이번 결함에 없는 이슈가 고쳐졌다고 볼 수 있는가. key는 표시에서 프로젝트 부분을 뺀 것.

    체크리스트 항목은 이번에 다시 검사해 PASS일 때, 보안 결함은 그 잠금 파일을 끝까지 검사했을 때만 고쳐진 것으로 본다.
    QA가 그때그때 더한 항목(REQ-ADD)과 예전 형식의 표시(커밋 번호가 든 것)는 다시 검사했는지 알 수 없어 두지 않는다.
    """
    if CHECKLIST_ID.fullmatch(key):
        return key in passed
    if key.startswith("OSV:"):
        return key.split(":")[1] in scanned
    return False


def _sync_issues(repository: str | None, project_id: int, sha: str, defects: list[dict],
                 passed: set[str], scanned: list[str]) -> tuple[int, list[str]]:
    """결함과 GitHub 이슈를 맞춘다. (이슈를 남기지 못한 결함 수, 이번에 닫은 이슈 주소)

    - 이번 결함: 열린 이슈가 있으면 재현됐다는 댓글, 닫힌 이슈가 있으면 다시 열기, 없으면 새로 만든다
    - 열린 이슈인데 이번엔 결함이 아니고 다시 검사해 통과했으면: 댓글을 달고 닫는다
    """
    for d in defects:
        d["issue_url"] = None
    if not repository:
        return len(defects), []
    try:
        issues = github.qa_issues(repository, _marker_prefix(project_id))
    except Exception:
        return len(defects), []  # 있는 이슈를 모르면 같은 결함을 또 올리게 되므로 아무것도 하지 않는다

    short, failed, current = sha[:12], 0, {}
    for d in defects:
        marker = _marker(project_id, d)
        if marker in current:  # 이번 검사에서 같은 표시의 결함이 또 나왔다: 앞 결함의 이슈를 같이 쓴다
            d["issue_url"] = current[marker]
            continue
        current[marker] = None
        issue = issues.get(marker)
        if issue and issue["state"] == "open":
            # 이슈는 이미 있다. 재현 댓글을 달지 못해도 결함은 그 이슈에 이어 둔다
            d["issue_url"] = current[marker] = issue["url"]
            try:
                github.comment_issue(repository, issue["number"], f"커밋 `{short}`에서도 재현됩니다.")
            except Exception:
                pass
            continue
        try:
            if issue:
                github.set_issue_state(repository, issue["number"], "open", f"커밋 `{short}`에서 다시 나타나 이슈를 다시 엽니다.")
            else:
                title = d.get("title") or f"[QA] {d['id']} {d['name']}"
                body = f"Orbit QA(A06)가 커밋 `{short}`을 검사하다 찾은 결함입니다.\n\n{d['body']}\n\n<!-- {marker} -->"
                issue = {"url": github.create_issue(repository, title, body)}
            d["issue_url"] = current[marker] = issue["url"]
        except Exception:
            failed += 1

    closed = []
    prefix = _marker_prefix(project_id)
    for marker, issue in issues.items():
        if issue["state"] != "open" or marker in current or not _fixed(marker[len(prefix):], passed, scanned):
            continue
        try:
            github.set_issue_state(repository, issue["number"], "closed", f"커밋 `{short}`에서 다시 검사해 통과했습니다. Orbit QA(A06)가 닫습니다.")
            closed.append(issue["url"])
        except Exception:
            pass  # 닫지 못한 이슈는 다음 QA에서 다시 시도한다
    return failed, closed


# ── A06 ───────────────────────────────────────────────────


def qa_url(pid: int) -> str:
    """QA 환경 주소. A06은 같은 서버에서 열므로, QA_HOST가 있으면 그것을(예: 127.0.0.1), 없으면 배포 주소의 호스트를 쓴다."""
    return f"http://{config.QA_HOST or config.DEPLOY_HOST}:{config.QA_PORT_BASE + pid}"


def qa(ctx: dict, sha: str) -> dict:
    pid, run_id = ctx["project_id"], ctx["run_id"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
        raise RuntimeError("A04가 통과시킨 커밋 SHA가 없습니다.")

    root = workspace_dir(pid)
    out = qa_root(pid, run_id) / sha[:12]
    folder = config.DATA_DIR / "qa" / "checkout" / root.name
    project = f"orbit-qa-p{pid}"
    port = config.QA_PORT_BASE + pid
    url = qa_url(pid)

    _checkout(root, folder, sha)
    if not (folder / "docker-compose.yml").exists():
        raise RuntimeError("저장소 최상위에 docker-compose.yml이 없어 QA 환경을 띄울 수 없습니다.")
    env = {"ORBIT_PORT": str(port), "GIT_SHA": sha}
    try:
        if config.USE_CONTAINER:
            sandbox.check_compose(folder, project, env, port)
        _compose_up(folder, project, env)
        _wait_ready(url)

        name = (ctx["planning"].get("overview") or {}).get("project_name") or f"p{pid}"
        run_dir = _run_qa(name, url, out)
        osv, sec_defects, scanned = _security(folder, sha, project)  # QA 환경을 내리기 전에 (설치 목록을 받는다)
        security = {"의존성": {"status": osv, "reason": ""}, **_security_tests(url, folder, run_dir, out, _requirements(ctx["planning"]))}
        (run_dir / "security.json").write_text(json.dumps(security, ensure_ascii=False), encoding="utf-8")
        _run_qa(name, url, out)  # 탐색은 끝났으므로 다시 검사하지 않고, 보안 검사까지 넣어 보고서만 다시 만든다
        defects, counts, checks = _defects(run_dir)
        passed = {c["id"] for c in checks if c["status"] == "PASS"}  # 고쳐진 결함의 이슈를 닫는 데 쓴다
        defects += sec_defects
    finally:
        # 내리지 못해도 QA 결과는 남긴다. 다만 QA 포트에 컨테이너가 남았을 수 있으니 서버 로그에 적는다
        try:
            _compose_down(folder, project, env)
        except Exception:
            log.exception("QA 환경을 내리지 못했습니다: %s (포트 %s)", project, port)

    failed, closed = _sync_issues(ctx["target"].get("repository"), pid, sha, defects, passed, scanned)
    pdf = _report_pdf(out, out / "qa_stdout.log")
    # 같은 표시의 결함은 이슈 하나를 같이 쓰므로, 주소는 한 번씩만 모은다 (실행 기록의 이슈 링크가 겹치지 않게)
    issue_urls = list(dict.fromkeys(d["issue_url"] for d in defects if d.get("issue_url")))

    summary = f"QA 결함 {len(defects)}건"
    if defects:
        summary += f", 이슈 {len(issue_urls)}건 등록"
        if failed:
            summary += f" ({failed}건은 등록하지 못함)"
    if closed:
        summary += f", 고쳐진 결함 이슈 {len(closed)}건 닫음"
    summary += f" · 보안 검사: {_security_summary(security, counts)}"
    return {
        "sha": sha, "url": url, "defect_count": len(defects),
        "defects": [{k: d.get(k) for k in ("id", "name", "phase", "note", "body", "issue_url")} for d in defects],
        "issue_urls": issue_urls, "closed_issue_urls": closed, "security_status": _security_status(security), "security": security, "counts": counts, "checks": checks,
        "report_path": str(pdf) if pdf else None, "summary": summary,
    }
