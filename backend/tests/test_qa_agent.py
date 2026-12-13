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
