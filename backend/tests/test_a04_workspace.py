"""A04가 다시 시도될 때 작업 공간을 후보 커밋으로 맞추는지 (_back_to_candidate). 모델은 부르지 않는다."""

import pytest

from agents import a04_tester
from workspace_server import gitops


def _commit(root, name, message):
    (root / name).write_text(name)
    gitops.git(root, "add", "-A")
    gitops.git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)
    return gitops.git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    gitops.git(tmp_path, "init", "-q")
    return tmp_path, _commit(tmp_path, "app.py", "run-1 FEAT-001 후보")


def test_retry_after_a04_commit_goes_back_to_candidate(repo):
    """테스트를 커밋한 뒤 멈춘 A04를 다시 시도하면, 그 커밋과 쓰다 만 파일을 치우고 후보에서 시작한다."""
    root, sha = repo
    _commit(root, "test_a04_app.py", f"run-1 FEAT-001 {a04_tester.A04_COMMIT}")
    (root / "test_a04_half.py").write_text("쓰다 만 파일")

    a04_tester._back_to_candidate(root, sha)
    assert gitops.git(root, "rev-parse", "HEAD") == sha
    assert gitops.git(root, "status", "--porcelain") == ""


def test_dirty_candidate_is_cleaned(repo):
    """커밋 전에 멈춰 파일만 바뀐 경우도 후보 그대로로 돌린다."""
    root, sha = repo
    (root / "app.py").write_text("")
    a04_tester._back_to_candidate(root, sha)
    assert (root / "app.py").read_text() == "app.py"


def test_other_commit_on_top_is_not_reset(repo):
    """A04가 만들지 않은 커밋이 있으면 지우지 않고 멈춘다."""
    root, sha = repo
    other = _commit(root, "more.py", "run-1 FEAT-001 다른 변경")
    with pytest.raises(Exception, match="후보 커밋"):
        a04_tester._back_to_candidate(root, sha)
    assert gitops.git(root, "rev-parse", "HEAD") == other


def _plan():
    return {"items": [
        {"ac_id": "AC-001-01", "method": "api", "test_file": "tests/test_auth.py", "test_name": "test_signup"},
        {"ac_id": "AC-001-02", "method": "api", "test_file": "tests/test_auth.py", "test_name": "test_signup_dup"},
        {"ac_id": "AC-001-02", "method": "ui", "test_file": "tests/test_ui.py", "test_name": "test_signup_dup_ui"},
    ], "pending_ac_ids": []}


def test_each_test_gets_its_own_file():
    """테스트마다 파일이 따로라서 A04가 모델로 파일을 합치지 않는다. 한 완료 조건에 둘이면 번호를 붙인다."""
    plan = a04_tester._own_test_files(_plan())
    assert [i["test_file"] for i in plan["items"]] == [
        "tests/test_a04_ac_001_01.py", "tests/test_a04_ac_001_02.py", "tests/test_a04_ac_001_02_2.py"]


def test_commit_writes_drafts_without_model_and_empties_old_files(repo):
    """초안을 모델 없이 그대로 커밋하고, 지난 회차의 옛 이름 A04 파일은 비워서 같이 커밋한다."""
    root, sha = repo
    (root / "tests").mkdir()
    sha = _commit(root, "tests/test_a04_auth.py", f"run-1 FEAT-001 {a04_tester.A04_COMMIT}")
    plan = a04_tester._own_test_files(_plan())
    criteria = [{"id": "AC-001-01", "feature_id": "FEAT-001"}, {"id": "AC-001-02", "feature_id": "FEAT-001"}]
    drafts = [{"ac_id": i["ac_id"], "test_file": i["test_file"], "test_name": i["test_name"],
               "code": f"def {i['test_name']}():\n    assert True\n"} for i in plan["items"]]

    def no_model(prompt):
        raise AssertionError("모델을 부르면 안 된다")

    test_sha = a04_tester._commit_tests(a04_tester._Workspace(1, root), root, sha, criteria, plan, drafts, no_model)
    assert test_sha == gitops.git(root, "rev-parse", "HEAD") != sha
    assert gitops.git(root, "status", "--porcelain") == ""
    for d in drafts:
        assert gitops.git(root, "show", f"{test_sha}:{d['test_file']}") == d["code"].rstrip()
    assert gitops.git(root, "show", f"{test_sha}:tests/test_a04_auth.py") == ""


def test_ui_tests_get_frontend_build_and_collection_errors_do_not_stop_run(tmp_path, monkeypatch):
    """Playwright 테스트가 있으면 pytest 전에 프런트를 설치·빌드하고, 수집 오류가 있어도 나머지 테스트는 돈다."""
    gitops.git(tmp_path, "init", "-q")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a04_ac_001_01_2.py").write_text("from playwright.sync_api import expect\n")
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package.json").write_text('{"scripts": {"build": "vite build"}}')
    calls = []
    monkeypatch.setattr(a04_tester.sandbox, "run", lambda root, pid, args: calls.append(args) or
                        {"exit_code": 0, "timed_out": False, "stdout": "", "stderr": ""})

    a04_tester._run_in_docker(tmp_path, 3, "abc")
    assert calls[:2] == [["npm", "install", "--prefix", "frontend"], ["npm", "run", "build", "--prefix", "frontend"]]
    assert calls[0] in a04_tester.sandbox.NEEDS_NETWORK          # 설치만 네트워크
    assert "--continue-on-collection-errors" in calls[-1]
    excluded = (tmp_path / ".git" / "info" / "exclude").read_text().split()
    assert {".orbit/", "node_modules/", "/frontend/dist/"} <= set(excluded)


def test_build_outputs_are_removed_after_tests(tmp_path, monkeypatch):
    """빌드로 생긴 node_modules·dist는 테스트 뒤 지운다. 남기면 A03 수정이 파일 목록 상한에 걸려 소스를 못 고친다."""
    gitops.git(tmp_path, "init", "-q")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_ui.py").write_text("from playwright.sync_api import expect\n")
    front = tmp_path / "frontend"
    (front / "src").mkdir(parents=True)
    (front / "package.json").write_text('{"scripts": {"build": "vite build"}}')
    (front / "src" / "styles.css").write_text("body {}")
    gitops.git(tmp_path, "add", "-A")
    gitops.git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c")

    def fake_run(root, pid, args):
        if args[:2] == ["npm", "install"]:
            (front / "node_modules" / "vite").mkdir(parents=True)
            (front / "node_modules" / "vite" / "index.js").write_text("")
        if args[:3] == ["npm", "run", "build"]:
            (front / "dist").mkdir()
            (front / "dist" / "index.html").write_text("")
        return {"exit_code": 0, "timed_out": False, "stdout": "", "stderr": ""}
    monkeypatch.setattr(a04_tester.sandbox, "run", fake_run)

    a04_tester._run_in_docker(tmp_path, 3, "abc")
    assert not (front / "node_modules").exists() and not (front / "dist").exists()
    assert (front / "src" / "styles.css").read_text() == "body {}"   # 커밋된 소스는 그대로


def test_no_frontend_build_without_playwright_tests(tmp_path, monkeypatch):
    gitops.git(tmp_path, "init", "-q")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a04_ac_001_01.py").write_text("def test_x():\n    pass\n")
    (tmp_path / "package.json").write_text('{"scripts": {"build": "vite build"}}')
    calls = []
    monkeypatch.setattr(a04_tester.sandbox, "run", lambda root, pid, args: calls.append(args) or
                        {"exit_code": 0, "timed_out": False, "stdout": "", "stderr": ""})
    a04_tester._run_in_docker(tmp_path, 3, "abc")
    assert [c[0] for c in calls] == ["python3"]
