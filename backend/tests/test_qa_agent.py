"""A06 QA 연결 코드(agents/a06_qa.py)에서 외부 도구 없이 확인할 수 있는 부분."""

import json

from agents import a06_qa


def _result(status, id_, name):
    return {"id": id_, "test_name": name, "input_action": "빈 값으로 저장", "expected_result": "안내가 보인다",
            "actual_result": "저장됐다", "status": status, "note": "재현됨", "evidence": []}


def test_defects_are_fail_results_of_exploratory_phase(tmp_path):
    (tmp_path / "exploratory_result.json").write_text(json.dumps({"results": [
        _result("PASS", "EXP-01-01", "프로그램 접속"), _result("FAIL", "EXP-02-01", "필수 입력 검증"),
        _result("NOT_TESTED", "EXP-03-01", "로그인"),
    ]}), encoding="utf-8")
    # 2차 요구사항 검사는 하지 않는다 (A04와 겹친다). 예전 결과 파일이 남아 있어도 읽지 않는다
    (tmp_path / "requirement_result.json").write_text(json.dumps({"results": [_result("FAIL", "REQ-01-03", "중복 예약")]}), encoding="utf-8")
    defects, counts, checks = a06_qa._defects(tmp_path)
    assert [(d["id"], d["phase"]) for d in defects] == [("EXP-02-01", "1차 탐색")]
    assert counts == {"1차 탐색": {"PASS": 1, "FAIL": 1, "NOT_TESTED": 1}}
    assert "실제 결과: 저장됐다" in defects[0]["body"]
    # QA 화면의 탭: 통과·못 함까지 모든 판정이 단계와 함께 남는다
    assert [(c["phase"], c["id"], c["status"]) for c in checks] == [
        ("1차 탐색", "EXP-01-01", "PASS"), ("1차 탐색", "EXP-02-01", "FAIL"), ("1차 탐색", "EXP-03-01", "NOT_TESTED"),
    ]
    assert checks[0]["actual_result"] == "저장됐다" and checks[0]["input_action"] == "빈 값으로 저장"


class FakeIssues:
    """GitHub 이슈 흉내. 이슈 번호 → {title, body, state, comments}"""

    def __init__(self, monkeypatch, repo="team/demo"):
        self.repo, self.items, self.fail_titles = repo, {}, set()
        monkeypatch.setattr(a06_qa.github, "qa_issues", self.qa_issues)
        monkeypatch.setattr(a06_qa.github, "create_issue", self.create)
        monkeypatch.setattr(a06_qa.github, "comment_issue", self.comment)
        monkeypatch.setattr(a06_qa.github, "set_issue_state", self.set_state)

    def url(self, n):
        return f"https://github.com/{self.repo}/issues/{n}"

    def add(self, marker, state="open"):
        n = len(self.items) + 1
        self.items[n] = {"title": "옛 이슈", "body": f"-\n\n<!-- {marker} -->", "state": state, "comments": []}
        return n

    def qa_issues(self, repo, prefix):
        out = {}
        for n, it in self.items.items():
            marker = it["body"].split("<!-- ")[1].split(" -->")[0]
            if marker.startswith(prefix):
                out.setdefault(marker, {"number": n, "url": self.url(n), "state": it["state"]})
        return out

    def create(self, repo, title, body):
        if title in self.fail_titles:
            raise RuntimeError("403")
        n = len(self.items) + 1
        self.items[n] = {"title": title, "body": body, "state": "open", "comments": []}
        return self.url(n)

    def comment(self, repo, number, body):
        self.items[number]["comments"].append(body)

    def set_state(self, repo, number, state, comment=None):
        if comment:
            self.comment(repo, number, comment)
        self.items[number]["state"] = state


def _d(id_, name="이름", note="-"):
    return {"id": id_, "name": name, "note": note, "body": "-"}


def test_sync_creates_issues_once_across_commits(monkeypatch):
    """커밋이 바뀌어도 같은 결함이면 새 이슈를 만들지 않고, 열린 이슈에 재현 댓글을 단다. 등록 실패는 센다."""
    gh = FakeIssues(monkeypatch)
    gh.fail_titles.add("[QA] REQ-ADD-001 실패할 것")
    first = [_d("EXP-02-01", "필수 입력"), _d("REQ-ADD-001", "실패할 것")]
    assert a06_qa._sync_issues("team/demo", 3, "a" * 40, first, set(), []) == (1, [])
    assert first[0]["issue_url"] == gh.url(1) and first[1]["issue_url"] is None
    assert gh.items[1]["body"].endswith("<!-- orbit-qa:p3:EXP-02-01 -->")

    again = [_d("EXP-02-01", "필수 입력")]
    assert a06_qa._sync_issues("team/demo", 3, "b" * 40, again, set(), []) == (0, [])
    assert again[0]["issue_url"] == gh.url(1) and len(gh.items) == 1
    assert gh.items[1]["comments"] == ["커밋 `bbbbbbbbbbbb`에서도 재현됩니다."]

    nowhere = [_d("X")]
    assert a06_qa._sync_issues(None, 3, "a" * 40, nowhere, set(), []) == (1, []) and nowhere[0]["issue_url"] is None


def test_sync_closes_fixed_issues_only_when_rechecked(monkeypatch):
    """다시 검사해 통과한 체크리스트 항목, 끝까지 검사한 잠금 파일의 사라진 취약점만 닫는다."""
    gh = FakeIssues(monkeypatch)
    fixed = gh.add("orbit-qa:p3:EXP-02-01")
    untested = gh.add("orbit-qa:p3:EXP-03-01")                       # 이번에 PASS가 아님 (NOT_TESTED 등)
    added = gh.add("orbit-qa:p3:REQ-ADD-001:즉석 항목")                 # QA가 그때그때 더한 항목
    osv_fixed = gh.add("orbit-qa:p3:OSV:requirements.txt:anyio 취약점")
    osv_error = gh.add("orbit-qa:p3:OSV:frontend/package-lock.json:x 취약점")  # 이 잠금 파일은 검사가 error
    old = gh.add("orbit-qa:p3:aaaaaaaaaaaa:EXP-02-01:필수 입력")          # 예전 형식 (커밋 번호가 든 표시)
    other = gh.add("orbit-qa:p31:EXP-02-01")                          # 다른 프로젝트

    failed, closed = a06_qa._sync_issues("team/demo", 3, "c" * 40, [], {"EXP-02-01"}, ["requirements.txt"])
    assert failed == 0 and closed == [gh.url(fixed), gh.url(osv_fixed)]
    assert gh.items[fixed]["comments"] == ["커밋 `cccccccccccc`에서 다시 검사해 통과했습니다. Orbit QA(A06)가 닫습니다."]
    assert [gh.items[n]["state"] for n in (untested, added, osv_error, old, other)] == ["open"] * 5


def test_sync_reopens_issue_when_defect_returns(monkeypatch):
    gh = FakeIssues(monkeypatch)
    n = gh.add("orbit-qa:p3:EXP-02-01", state="closed")
    defects = [_d("EXP-02-01"), _d("EXP-02-01")]  # 같은 표시가 한 번에 두 번 나와도 이슈는 하나
    assert a06_qa._sync_issues("team/demo", 3, "d" * 40, defects, set(), []) == (0, [])
    assert gh.items[n]["state"] == "open" and gh.items[n]["comments"] == ["커밋 `dddddddddddd`에서 다시 나타나 이슈를 다시 엽니다."]
    assert [d["issue_url"] for d in defects] == [gh.url(n)] * 2 and len(gh.items) == 1


def test_sync_does_nothing_when_issue_list_fails(monkeypatch):
    """있는 이슈를 모르면 같은 결함을 또 올리게 되므로 만들지도 닫지도 않는다."""
    gh = FakeIssues(monkeypatch)

    def broken(repo, prefix):
        raise RuntimeError("401")

    monkeypatch.setattr(a06_qa.github, "qa_issues", broken)
    defects = [_d("EXP-02-01")]
    assert a06_qa._sync_issues("team/demo", 3, "a" * 40, defects, {"EXP-01-01"}, []) == (1, [])
    assert gh.items == {} and defects[0]["issue_url"] is None


def test_github_qa_issues_reads_markers_with_spaces(monkeypatch):
    """이슈 본문 끝의 표시는 빈칸이 들어 있어도 통째로 읽고, PR과 다른 프로젝트 표시는 뺀다."""
    from integrations import github

    items = [
        {"number": 2, "html_url": "u2", "state": "open", "body": "x\n\n<!-- orbit-qa:p3:REQ-ADD-001:빈 제목 저장 -->"},
        {"number": 1, "html_url": "u1", "state": "closed", "body": "<!-- orbit-qa:p3:EXP-02-01 -->"},
        {"number": 3, "html_url": "u3", "state": "open", "body": "<!-- orbit-qa:p31:EXP-02-01 -->"},
        {"number": 4, "html_url": "u4", "state": "open", "body": "<!-- orbit-qa:p3:EXP-09-09 -->", "pull_request": {}},
    ]
    monkeypatch.setattr(github.config, "GITHUB_TOKEN", "t")
    monkeypatch.setattr(github.httpx, "get", lambda *a, **k: type("R", (), {"status_code": 200, "json": lambda self: items})())
    assert github.qa_issues("team/demo", "orbit-qa:p3:") == {
        "orbit-qa:p3:REQ-ADD-001:빈 제목 저장": {"number": 2, "url": "u2", "state": "open"},
        "orbit-qa:p3:EXP-02-01": {"number": 1, "url": "u1", "state": "closed"},
    }


def _fake_docker(monkeypatch, containers):
    """docker ps / exec 흉내. containers = {컨테이너 이름: (서비스, pip freeze 출력 또는 None(파이썬 없음))}"""
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == ["docker", "ps"]:
            out = "\n".join(f"{n}\t{s}" for n, (s, _) in containers.items())
            return type("R", (), {"returncode": 0, "stdout": out, "stderr": ""})()
        if cmd[:2] == ["docker", "exec"]:
            freeze = containers[cmd[2]][1]
            return type("R", (), {"returncode": 0 if freeze else 127, "stdout": freeze or "", "stderr": ""})()
        raise AssertionError(cmd)

    monkeypatch.setattr(a06_qa.subprocess, "run", run)
    return calls


def _fake_osv(monkeypatch, vulnerable=()):
    """OSV 검사 흉내: vulnerable에 든 파일은 fail(취약점 하나), 나머지는 pass."""
    scans = []

    def run_osv_scan(folder, lockfile, timeout_seconds):
        scans.append(lockfile)
        return {"status": "fail" if lockfile in vulnerable else "pass", "report": None, "message": None}

    def drafts(scan, tested_sha, lockfile):
        return [{"title": f"[QA][SCA] x 1.0 ({lockfile})", "body": "-"}] if scan["status"] == "fail" else []

    monkeypatch.setattr(a06_qa.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(a06_qa, "_load_qa_security", lambda: (drafts, run_osv_scan))
    return scans


def test_security_scans_installed_packages_instead_of_requirements(tmp_path, monkeypatch):
    """컨테이너에 실제 설치된 Python 패키지를 검사하고, 범위만 적힌 requirements.txt는 건너뛴다 (진짜 잠금 파일은 그대로)."""
    (tmp_path / "requirements.txt").write_text("fastapi>=0.110\n", encoding="utf-8")
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package-lock.json").write_text("{}", encoding="utf-8")
    calls = _fake_docker(monkeypatch, {
        "orbit-qa-p3-app-1": ("app", "anyio==4.16.0\n-e git+https://x#egg=y\nidna==3.21\n"),
        "orbit-qa-p3-web-1": ("web", None),  # nginx: 파이썬 없음
    })
    scans = _fake_osv(monkeypatch)

    status, defects, scanned = a06_qa._security(tmp_path, "a" * 40, "orbit-qa-p3")
    installed = ".orbit-qa/installed/app/requirements.txt"
    assert scans == [installed, "frontend/package-lock.json"]
    assert (tmp_path / installed).read_text(encoding="utf-8") == "anyio==4.16.0\nidna==3.21\n"
    assert status == "pass" and defects == []
    # requirements.txt로 전에 연 보안 이슈도 고쳐졌는지 볼 수 있게 검사한 것으로 친다
    assert scanned == [installed, "frontend/package-lock.json", "requirements.txt"]
    assert "label=com.docker.compose.project=orbit-qa-p3" in calls[0]


def test_security_falls_back_to_requirements_without_python_container(tmp_path, monkeypatch):
    (tmp_path / "requirements.txt").write_text("fastapi>=0.110\n", encoding="utf-8")
    _fake_docker(monkeypatch, {"orbit-qa-p3-web-1": ("web", None)})
    scans = _fake_osv(monkeypatch, vulnerable={"requirements.txt"})
    status, defects, scanned = a06_qa._security(tmp_path, "a" * 40, "orbit-qa-p3")
    assert scans == ["requirements.txt"] and status == "fail" and scanned == ["requirements.txt"]
    assert [d["note"] for d in defects] == ["requirements.txt"]


def test_qa_process_gets_no_orbit_secrets(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("HOME", "/home/orbit")
    env = a06_qa._qa_env()
    assert "GITHUB_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env and env["HOME"] == "/home/orbit"


def test_run_qa_calls_phase1_runner_and_reuses_finished_run(tmp_path, monkeypatch):
    """1차 탐색 실행기만 부른다. 같은 커밋의 1차를 끝낸 폴더가 있으면 그 폴더를 다시 넘겨 보고서만 만들게 한다."""
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        return type("R", (), {"returncode": 0, "stdout": "[QA 완료] x.pdf", "stderr": ""})()

    monkeypatch.setattr(a06_qa.subprocess, "run", fake_run)
    first = a06_qa._run_qa("p1", "http://x", tmp_path)
    cmd, kw = calls[0]
    assert cmd[3] == str(a06_qa.QA_RUNNER) and a06_qa.QA_RUNNER.name == "qa_phase1.py"
    assert cmd[cmd.index("--run-dir") + 1] == str(first) and first.parent == tmp_path / "runs"
    assert "--context" not in cmd and kw["cwd"] == a06_qa.QA_DIR / "exploratory_test"

    (first / "exploratory_result.json").write_text("{}", encoding="utf-8")  # 1차를 끝내고 PDF에서 멈춘 상태
    again = a06_qa._run_qa("p1", "http://x", tmp_path)
    assert again == first and calls[1][0][calls[1][0].index("--run-dir") + 1] == str(first)


def test_run_qa_raises_when_runner_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(a06_qa.subprocess, "run", lambda cmd, **kw: type(
        "R", (), {"returncode": 1, "stdout": "[QA 시작] p1\n[QA 실패] 결과가 비어 있습니다", "stderr": ""})())
    import pytest
    with pytest.raises(RuntimeError, match="QA 실패"):
        a06_qa._run_qa("p1", "http://x", tmp_path)


def test_compose_down_uses_same_file_and_reports_failure(monkeypatch, tmp_path):
    """QA 환경은 띄울 때와 같은 compose 파일과 값으로 내리고, 실패하면 숨기지 않는다."""
    import subprocess

    import pytest

    seen = {}

    def fake_run(cmd, **kw):
        seen.update(cmd=cmd, env=kw["env"])
        return subprocess.CompletedProcess(cmd, 1, "", "no such service")

    monkeypatch.setattr(a06_qa.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="compose down 실패"):
        a06_qa._compose_down(tmp_path, "orbit-qa-p1", {"ORBIT_PORT": "9001"})
    assert seen["cmd"][:4] == ["docker", "compose", "-f", "docker-compose.yml"] and "down" in seen["cmd"]
    assert seen["env"]["ORBIT_PORT"] == "9001"


def test_comment_failure_does_not_lose_issue_link_or_close(monkeypatch):
    """토큰에 댓글 권한이 없어 댓글이 403이어도, 열린 이슈에 결함을 잇고 고쳐진 이슈는 닫는다."""
    from integrations import github
    real_set_state = github.set_issue_state  # FakeIssues가 바꾸기 전의 진짜 함수
    gh = FakeIssues(monkeypatch)
    still = gh.add("orbit-qa:p3:EXP-02-01")
    fixed = gh.add("orbit-qa:p3:EXP-03-01")

    def no_comment(repo, number, body):
        raise github.McpError("403 Resource not accessible by personal access token")

    monkeypatch.setattr(a06_qa.github, "comment_issue", no_comment)
    monkeypatch.setattr(github, "comment_issue", no_comment)
    patched = []
    monkeypatch.setattr(github.httpx, "patch", lambda url, **kw: patched.append((url, kw["json"])) or type("R", (), {"status_code": 200})())
    monkeypatch.setattr(github, "set_issue_state", real_set_state)
    monkeypatch.setattr(github.config, "GITHUB_TOKEN", "t")

    defects = [_d("EXP-02-01")]
    failed, closed = a06_qa._sync_issues("team/demo", 3, "e" * 40, defects, {"EXP-03-01"}, [])
    assert failed == 0 and defects[0]["issue_url"] == gh.url(still)
    assert closed == [gh.url(fixed)]
    assert patched == [(f"https://api.github.com/repos/team/demo/issues/{fixed}", {"state": "closed", "state_reason": "completed"})]


def test_qa_url_uses_qa_host_and_falls_back_to_deploy_host(monkeypatch):
    """QA 환경은 같은 서버의 A06만 연다. QA_HOST가 있으면 그 주소로, 없으면 배포 호스트로 연다."""
    import config

    monkeypatch.setattr(config, "DEPLOY_HOST", "orbit.example.com")
    monkeypatch.setattr(config, "QA_PORT_BASE", 9500)
    monkeypatch.setattr(config, "QA_HOST", "")
    assert a06_qa.qa_url(17) == "http://orbit.example.com:9517"
    monkeypatch.setattr(config, "QA_HOST", "127.0.0.1")
    assert a06_qa.qa_url(17) == "http://127.0.0.1:9517"


# ── 정적·동적 보안 검사 ───────────────────────────────────

# 실행기를 실제처럼 별도 프로세스로 띄우고, Codex와 Semgrep만 흉내 낸다 (팀원 코드의 schemas 이름이 Orbit 것과 겹치지 않는지도 본다)
FAKE_SECURITY = """
import importlib.util, json, sys
runner, mode = sys.argv[1], sys.argv[2]
spec = importlib.util.spec_from_file_location("qa_security_tests", runner)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
asked = []

def row(id_, status, kind, tool, source, quote):
    return {"id": id_, "test_name": "-", "input_action": "-", "expected_result": "-", "actual_result": "봤다", "status": status,
            "note": "메모", "evidence": [{"evidence_type": kind, "tool": tool, "source": source, "observation": quote}]}

def codex(prompt, use_playwright=True, evidence_records=None, target_url=None, **kw):
    asked.append("dynamic" if use_playwright else "static")
    if not use_playwright:
        return {"results": [row("SAST-03-01", "FAIL", "STATIC", "code-review", "app.py", "db.execute(query + name)"),
                            row("SAST-03-02", "PASS", "STATIC", "code-review", "app.py", "여기 없는 코드입니다")]}
    if mode == "dynamic_down":
        raise RuntimeError("Playwright MCP 시작 실패")
    evidence_records.append({"evidence_id": "PW-1", "success": True, "tool": "browser_snapshot", "observation": "관리자 화면에 들어왔습니다"})
    seen = ("BROWSER", "browser_snapshot", target_url + "/admin", "관리자 화면에 들어왔습니다")
    return {"results": [row("DAST-02-05", "PASS", *seen), row("DAST-05-04", "FAIL", *seen)]}

m.static_tester.run_codex_with_approvals = m.dynamic_tester.run_codex_with_approvals = codex
m.shutil.which = lambda name: None if mode == "no_semgrep" else name
m.static_tester.run_semgrep = lambda workspace, timeout: {"status": "completed", "report": {"results": []}, "message": None}
sys.argv = [runner, *sys.argv[3:]]
code = m.main()
print("ASKED", json.dumps(asked))
raise SystemExit(code)
"""


def _run_security(tmp_path, mode):
    import subprocess
    import sys

    source, run_dir = tmp_path / "src", tmp_path / "run"
    source.mkdir(exist_ok=True)
    (source / "app.py").write_text("def find(name):\n    return db.execute(query + name)\n", encoding="utf-8")
    r = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", FAKE_SECURITY, str(a06_qa.QA_SECURITY_RUNNER), mode, "http://127.0.0.1:9503",
         "--source", str(source), "--run-dir", str(run_dir)],
        cwd=a06_qa.QA_SECURITY, capture_output=True, text=True, encoding="utf-8",
    )
    assert r.returncode == 0, r.stdout + r.stderr
    load = lambda f: json.loads((run_dir / f).read_text(encoding="utf-8"))  # noqa: E731
    return load("static_result.json"), load("dynamic_result.json"), json.loads(r.stdout.split("ASKED ")[1])


def test_security_runner_judges_static_and_dynamic(tmp_path):
    static, dynamic, asked = _run_security(tmp_path, "ok")
    by_id = {r["id"]: r for r in static["results"] + dynamic["results"]}
    assert asked == ["static", "dynamic"] and len(static["results"]) == len(dynamic["results"]) == 26
    assert static["status"] == "fail" and by_id["SAST-03-01"]["status"] == "FAIL"
    assert by_id["SAST-03-02"]["status"] == "NOT_TESTED"  # 근거로 든 코드가 실제 파일에 없으면 통과로 치지 않는다
    assert dynamic["status"] == "pass" and by_id["DAST-02-05"]["status"] == "PASS"
    # QA 환경은 늘 http라서 HTTPS 항목은 만든 서비스의 결함으로 보지 않는다
    assert by_id["DAST-05-04"]["status"] == "NOT_TESTED" and "http로만" in by_id["DAST-05-04"]["note"]

    # 같은 커밋을 다시 시도하면 끝낸 검사는 다시 하지 않는다
    assert _run_security(tmp_path, "ok")[2] == []


def test_security_runner_keeps_going_when_one_test_cannot_run(tmp_path):
    static, dynamic, asked = _run_security(tmp_path, "no_semgrep")
    assert static["status"] == "not_run" and "semgrep" in static["reason"] and asked == ["dynamic"]
    assert {r["status"] for r in static["results"]} == {"NOT_TESTED"} and dynamic["status"] == "pass"

    other = tmp_path / "other"
    other.mkdir()
    static, dynamic, _ = _run_security(other, "dynamic_down")
    assert static["status"] == "fail" and dynamic["status"] == "error"  # Codex가 멈춘 것을 "못 함"으로 숨기지 않는다
    # 오류로 끝난 검사만 다시 한다
    assert _run_security(other, "ok")[2] == ["dynamic"]


def test_security_defects_show_place_but_not_quoted_code(tmp_path):
    """보안 결함은 이슈 본문에 파일만 적고 근거 원문은 적지 않는다 (비밀값이 섞일 수 있다)."""
    (tmp_path / "exploratory_result.json").write_text(json.dumps({"results": [_result("PASS", "EXP-01-01", "접속")]}), encoding="utf-8")
    row = _result("FAIL", "SAST-04-01", "민감정보 하드코딩")
    row["evidence"] = [{"evidence_type": "STATIC", "tool": "code-review", "source": "app.py", "observation": "SECRET = 'abc123'"}]
    (tmp_path / "static_result.json").write_text(json.dumps({"status": "fail", "reason": "", "results": [row]}), encoding="utf-8")
    defects, counts, checks = a06_qa._defects(tmp_path)
    assert [(d["id"], d["phase"]) for d in defects] == [("SAST-04-01", "정적 보안")]
    assert "확인한 위치: app.py" in defects[0]["body"] and "abc123" not in defects[0]["body"]
    assert counts == {"1차 탐색": {"PASS": 1}, "정적 보안": {"FAIL": 1}} and len(checks) == 2
    assert a06_qa._marker(3, defects[0]) == "orbit-qa:p3:SAST-04-01"
    assert a06_qa._fixed("SAST-04-01", {"SAST-04-01"}, []) and not a06_qa._fixed("DAST-01-01", {"SAST-04-01"}, [])


def test_security_tests_never_stop_qa(tmp_path, monkeypatch):
    """보안 검사 프로세스가 멈추거나 결과를 남기지 못해도 예외 없이 오류로 적는다."""
    import subprocess

    calls = []

    def timeout(cmd, **kw):
        calls.append(cmd)
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(a06_qa.subprocess, "run", timeout)
    parts = a06_qa._security_tests("http://x", tmp_path, tmp_path, tmp_path, {})
    assert {p["status"] for p in parts.values()} == {"error"} and "제한 시간" in parts["정적 보안"]["reason"]

    # 정적은 끝내고 동적에서 멈췄으면 정적 결과는 살린다
    (tmp_path / "static_result.json").write_text(json.dumps({"status": "pass", "reason": "", "results": []}), encoding="utf-8")
    parts = a06_qa._security_tests("http://x", tmp_path, tmp_path, tmp_path, {})
    assert [p["status"] for p in parts.values()] == ["pass", "error"]

    calls.clear()
    monkeypatch.setattr(a06_qa.config, "QA_SECURITY_TESTS", False)
    parts = a06_qa._security_tests("http://x", tmp_path, tmp_path, tmp_path, {})
    assert calls == [] and {p["status"] for p in parts.values()} == {"not_run"}


def test_security_status_and_summary():
    part = lambda s: {"status": s, "reason": ""}  # noqa: E731
    parts = {"의존성": part("pass"), "정적 보안": part("fail"), "동적 보안": part("error")}
    counts = {"정적 보안": {"FAIL": 1, "PASS": 20, "NOT_TESTED": 2, "NOT_APPLICABLE": 3}}
    assert a06_qa._security_summary(parts, counts) == "의존성 통과, 정적 실패 1·통과 20·못 함 2, 동적 오류"
    assert a06_qa._security_status(parts) == "fail"
    assert a06_qa._security_status({"의존성": part("pass"), "정적 보안": part("not_run")}) == "not_run"
    assert a06_qa._security_status({"의존성": part("pass"), "정적 보안": part("pass")}) == "pass"


def test_qa_puts_security_results_in_output_and_report(tmp_path, monkeypatch):
    """qa() 전체: 탐색 → 의존성 → 정적·동적 → 보고서 다시 만들기 → 환경 내리기. 보고서는 실제로 만든다."""
    from pypdf import PdfReader

    order, folder = [], tmp_path / "checkout"
    real_run_qa = a06_qa._run_qa

    def checkout(root, target, sha):
        target.mkdir(parents=True)
        (target / "docker-compose.yml").write_text("services: {}", encoding="utf-8")

    def run_qa(name, url, out):
        order.append("보고서" if list(out.glob("runs/*/security.json")) else "탐색")
        if order == ["탐색"]:
            run_dir = out / "runs" / "1"
            run_dir.mkdir(parents=True)
            items = json.loads((a06_qa.QA_DIR / "exploratory_test/checklists/exploratory_checklist.json").read_text(encoding="utf-8"))["items"]
            rows = [{**_result("PASS", i["id"], i["test_name"]), "evidence_ids": []} for i in items]
            (run_dir / "exploratory_result.json").write_text(json.dumps({"evidence_log": "-", "results": rows}), encoding="utf-8")
            return run_dir
        return real_run_qa(name, url, out)

    def security_tests(url, source, run_dir, out, requirements):
        assert requirements["out_of_scope"] == ["로그인", "참가비 결제"]
        order.append("정적·동적")
        for file, row in (("static_result.json", _result("FAIL", "SAST-03-01", "SQL Injection")),
                          ("dynamic_result.json", _result("PASS", "DAST-02-05", "직접 URL 접근"))):
            (run_dir / file).write_text(json.dumps({"status": "-", "reason": "", "results": [row]}), encoding="utf-8")
        return {"정적 보안": {"status": "fail", "reason": ""}, "동적 보안": {"status": "pass", "reason": ""}}

    monkeypatch.setattr(a06_qa.config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(a06_qa.config, "USE_CONTAINER", False)
    monkeypatch.setattr(a06_qa, "workspace_dir", lambda pid: tmp_path / "demo")
    monkeypatch.setattr(a06_qa, "_checkout", checkout)
    monkeypatch.setattr(a06_qa, "_compose_up", lambda *a: None)
    monkeypatch.setattr(a06_qa, "_wait_ready", lambda *a: None)
    monkeypatch.setattr(a06_qa, "_compose_down", lambda *a: order.append("내림"))
    monkeypatch.setattr(a06_qa, "_run_qa", run_qa)
    monkeypatch.setattr(a06_qa, "_security", lambda *a: order.append("의존성") or ("pass", [], []))
    monkeypatch.setattr(a06_qa, "_security_tests", security_tests)
    ctx = {"project_id": 3, "run_id": 1, "planning": PLANNING, "target": {}}
    out = a06_qa.qa(ctx, "a" * 40)

    assert order == ["탐색", "의존성", "정적·동적", "보고서", "내림"]
    assert out["security_status"] == "fail" and list(out["security"]) == ["의존성", "정적 보안", "동적 보안"]
    assert [d["id"] for d in out["defects"]] == ["SAST-03-01"] and out["defect_count"] == 1
    assert out["summary"].endswith("보안 검사: 의존성 통과, 정적 실패 1, 동적 통과 1")
    text = "".join(p.extract_text() for p in PdfReader(out["report_path"]).pages)
    assert "SAST-03-01" in text and "DAST-02-05" in text and "EXP-01-01" in text


def test_static_codex_command_has_transport():
    """Codex 설정에 playwright가 없는 서버에서도 정적 검사의 Codex가 뜨게 실행 명령을 함께 준다."""
    code = """
import subprocess, sys
sys.path.insert(0, sys.argv[1])
import qa_security_tests as m
seen = []
subprocess.Popen = lambda command, **kw: seen.append(command)
off = ["codex", "-c", "mcp_servers.playwright.enabled=false"]
m.codex_app_server.subprocess.Popen(off)
m.codex_app_server.subprocess.Popen(["codex", "-c", "mcp_servers.playwright.enabled=true"])
assert seen[0] == off + ["-c", "mcp_servers.playwright.command=npx"], seen
assert len(seen[1]) == 3, seen
"""
    import subprocess
    import sys

    agents = a06_qa.QA_SECURITY_RUNNER.parent
    done = subprocess.run([sys.executable, "-c", code, str(agents)], capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stderr


PLANNING = {
    "overview": {"project_name": "행사 신청", "team_members": ["김하나"]},
    "user_problem": {"target_users": "운영진과 직원"},
    "release_scope": {
        "features": [
            {"id": "FEAT-001", "name": "행사 등록", "behavior_and_value": "행사를 올린다.", "included_in_release": True, "done_criteria": ["목록에 보인다."]},
            {"id": "FEAT-002", "name": "통계", "behavior_and_value": "다음에 만든다.", "included_in_release": False},
        ],
        "out_of_scope": ["로그인", "참가비 결제"],
    },
    "policies": {"eligibility_and_permissions": "사내망에 접속한 직원은 누구나 행사를 등록할 수 있다."},
    "release_plan": {"schedule": "1월"},
}


def test_security_tests_get_confirmed_requirements(tmp_path, monkeypatch):
    """보안 검사에 필요한 요구사항만 추려 파일로 넘긴다."""
    req = a06_qa._requirements(PLANNING)
    assert [f["name"] for f in req["features"]] == ["행사 등록"] and req["out_of_scope"] == ["로그인", "참가비 결제"]
    assert "김하나" not in json.dumps(req, ensure_ascii=False) and "release_plan" not in req and "data_rules" not in req
    assert a06_qa._requirements({}) == {}

    commands = []
    monkeypatch.setattr(a06_qa.config, "QA_SECURITY_TESTS", True)
    monkeypatch.setattr(a06_qa.subprocess, "run", lambda cmd, **kw: commands.append(cmd) or a06_qa.subprocess.CompletedProcess(cmd, 0, "", ""))
    a06_qa._security_tests("http://x", tmp_path, tmp_path, tmp_path, req)
    a06_qa._security_tests("http://x", tmp_path, tmp_path, tmp_path, {})
    assert commands[0][-2:] == ["--requirements", str(tmp_path / "requirements.json")] and "--requirements" not in commands[1]
    assert json.loads((tmp_path / "requirements.json").read_text(encoding="utf-8")) == req


def test_security_runner_uses_requirements(tmp_path):
    """요구사항이 지시문에 들어가고, 요구사항을 이유로 뺀 판정은 인용문이 실제 요구사항에 있을 때만 인정한다."""
    import subprocess
    import sys

    path = tmp_path / "requirements.json"
    path.write_text(json.dumps(a06_qa._requirements(PLANNING), ensure_ascii=False), encoding="utf-8")
    code = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import qa_security_tests as m
req = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
m._add_requirements(req)
load = lambda t: m.load_checklist(t.CHECKLIST_PATH)
static = m.static_tester.build_prompt(workspace=Path("."), checklist=load(m.static_tester), scan={"status": "completed", "report": {}, "message": None})
dynamic = m.dynamic_tester.build_prompt("http://x", Path("."), load(m.dynamic_tester), m._not_tested(m.static_tester.CHECKLIST_PATH, "-"))
for text, own in ((static, "SAST-01-01"), (dynamic, "DAST-01-01")):
    assert text.count("[확정한 요구사항]") == 1 and "참가비 결제" in text and own in text

notes = ['요구사항 근거: "로그인" 사내망 밖에서는 "누구나" 볼 수 있다.',
         '요구사항 근거: "사내망에 접속한 직원은 누구나 행사를 등록할 수 있다."',
         '요구사항 근거: "보안 헤더는 만들지 않는다"',
         '요구사항 근거: "누구나"',
         '요구사항 근거: 로그인은 제외',
         '파일 업로드 기능이 없다.']
results = m._not_tested(m.static_tester.CHECKLIST_PATH, "-")
for r, note in zip(results.results, notes):
    r.status, r.note = m.TestStatus.NOT_APPLICABLE, note
fail = results.results[len(notes)]
fail.status, fail.note = m.TestStatus.FAIL, '요구사항 근거: "없는 문장입니다"'
m._check_requirement_quotes(results, req)
print("GOT", json.dumps([r.status.value for r in results.results[:len(notes) + 1]]))
"""
    agents = a06_qa.QA_SECURITY_RUNNER.parent
    r = subprocess.run([sys.executable, "-X", "utf8", "-c", code, str(agents), str(path)], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(r.stdout.split("GOT ")[1]) == [
        "NOT_APPLICABLE", "NOT_APPLICABLE", "NOT_TESTED", "NOT_TESTED", "NOT_TESTED", "NOT_APPLICABLE", "FAIL"]
