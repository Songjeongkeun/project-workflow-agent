"""에이전트가 끝날 때마다 결과물이 그 에이전트의 브랜치에 올라가는지 (GitHub 대신 폴더 저장소 사용)."""

import config
from agents import AGENTS, stubs
from services import publish
from test_agent_screen import approve, start
from test_api import client  # noqa: F401
from workspace_server import gitops
from workspace_server.guards import workspace_dir


def test_each_agent_pushes_its_branch(client, monkeypatch, tmp_path):  # noqa: F811
    remote = tmp_path / "remote.git"
    remote.mkdir()
    gitops.git(remote, "init", "--bare")
    monkeypatch.setattr(config, "PUBLISH_BRANCHES", True)
    monkeypatch.setattr(config, "DEPLOY_REPOSITORY", "team/demo")
    monkeypatch.setattr(config, "WORKSPACE_ROOT", tmp_path / "ws")
    monkeypatch.setattr(publish, "_remote", lambda repository: str(remote))
    monkeypatch.setattr(publish, "_push", lambda root, sha, repo, branch: gitops.git(root, "push", "--force", str(remote), f"{sha}:refs/heads/{branch}"))

    def develop(ctx):  # 작업 공간에 실제 커밋을 만든다
        root = workspace_dir(ctx["project_id"])
        gitops.ensure_repo(root)
        (root / "app.py").write_text("print(1)\n", encoding="utf-8")
        gitops.git(root, "add", "-A")
        gitops.git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "code")
        return {**stubs.develop(ctx), "candidate_sha": gitops.git(root, "rev-parse", "HEAD")}

    monkeypatch.setitem(AGENTS, "develop", develop)
    pid, _, lee, _, choi = start(client)
    approve(client, pid, lee)   # G2 → A03 → A04 → G4
    approve(client, pid, choi)  # G4 → A05 → 완료

    branches = gitops.git(remote, "branch", "--format=%(refname:short)").split()
    assert branches == [f"p{pid}/A0{i}/{n}" for i, n in enumerate(("planning_agent", "design_agent", "code_agent", "test_agent", "deployer"), 1)]
    files = lambda b: gitops.git(remote, "ls-tree", "--name-only", f"p{pid}/{b}").split()  # noqa: E731
    assert files("A01/planning_agent") == ["acceptance_criteria.json", "brief.md", "planning.json"]
    assert files("A02/design_agent") == ["screen_plan.json", "screens.json"]
    assert files("A03/code_agent") == ["app.py"]
