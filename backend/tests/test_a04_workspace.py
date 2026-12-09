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
