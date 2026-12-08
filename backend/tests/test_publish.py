"""에이전트가 끝날 때마다 결과물이 그 에이전트의 브랜치에 올라가는지 (GitHub 대신 폴더 저장소 사용)."""

import config
from agents import AGENTS, stubs
from db import fetch_one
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


def test_branches_build_on_main_and_get_pull_requests(client, monkeypatch, tmp_path):  # noqa: F811
    """프로젝트 저장소: 코드와 문서 브랜치가 main 위에 쌓이고, 배포가 끝나면 브랜치마다 PR을 연다."""
    from db import fetch_all, get_connection, update
    from integrations import github
    from integrations.mcp_client import McpError
    from test_api import login, ok

    # GitHub 대신 폴더 저장소. 저장소를 만들 때처럼 main에 README 커밋이 하나 있다
    remote = tmp_path / "remote.git"
    remote.mkdir()
    gitops.git(remote, "init", "--bare", "-b", "main")
    seed = tmp_path / "seed"
    seed.mkdir()
    gitops.git(seed, "init", "-b", "main")
    (seed / "README.md").write_text("# room\n", encoding="utf-8")
    gitops.git(seed, "add", "-A")
    gitops.git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "Initial commit")
    gitops.git(seed, "push", str(remote), "main")
    main_sha = gitops.git(remote, "rev-parse", "main")

    monkeypatch.setattr(config, "PUBLISH_BRANCHES", True)
    monkeypatch.setattr(config, "WORKSPACE_ROOT", tmp_path / "ws")
    monkeypatch.setattr(publish, "_remote", lambda repository: str(remote))
    monkeypatch.setattr(publish, "_push", lambda root, sha, repo, branch: gitops.git(root, "push", "--force", str(remote), f"{sha}:refs/heads/{branch}"))
    monkeypatch.setattr(github, "default_branch", lambda repository: "main")
    opened = []

    def open_pr(repository, head, base, title, body):  # GitHub처럼: 브랜치가 없으면 no_branch, 이력이 이어지지 않으면 거절
        try:
            gitops.git(remote, "rev-parse", "--verify", f"refs/heads/{head}")
        except RuntimeError:
            return {"branch": head, "status": "no_branch", "url": None}
        try:
            gitops.git(remote, "merge-base", base, head)
        except RuntimeError:
            raise McpError(f"{head}: no history in common")
        opened.append((repository, head, base))
        return {"branch": head, "status": "opened", "url": f"https://github.com/{repository}/pull/{len(opened)}"}

    monkeypatch.setattr(github, "open_pull_request", open_pr)

    def develop(ctx):  # 작업 공간에 실제 커밋을 만든다
        root = workspace_dir(ctx["project_id"])
        (root / "app.py").write_text("print(1)\n", encoding="utf-8")
        gitops.git(root, "add", "-A")
        gitops.git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "code")
        return {**stubs.develop(ctx), "candidate_sha": gitops.git(root, "rev-parse", "HEAD")}

    monkeypatch.setitem(AGENTS, "develop", develop)

    # 프로젝트 저장소가 있는 프로젝트 (test_agent_screen.start와 같고, 기획 확정 전에 저장소를 정한다)
    kim, lee, park, choi = (login(client, u) for u in ("kim", "lee", "park", "choi"))
    pid = ok(client.post("/api/projects", json={"name": "회의실 예약"}, headers=kim), 201)["id"]
    with get_connection() as conn:
        update(conn, "projects", pid, repository="team/room")
    for who, role in (("lee", "designer"), ("park", "developer"), ("choi", "deployer")):
        ok(client.post(f"/api/projects/{pid}/members", json={"login_id": who, "roles": [role]}, headers=kim), 201)
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "description", "body": "회의실 예약"}, headers=kim), 202)
    q = ok(client.get(f"/api/projects/{pid}/messages", headers=kim))["questions"][0]
    ok(client.post(f"/api/projects/{pid}/messages", json={"kind": "answer", "body": "팀원", "answers": [{"question_id": q["id"]}]}, headers=kim), 202)
    plan = ok(client.get(f"/api/projects/{pid}/planning", headers=kim))
    run_id = ok(client.post(f"/api/projects/{pid}/planning/confirm", json={"version": plan["version"], "hash": plan["hash"]}, headers=kim))["run_id"]
    ok(client.post(f"/api/runs/{run_id}/scope-confirm", headers=lee))

    # 이미 쓰던 작업 공간: main과 따로 시작한 커밋이 있고 README가 겹친다
    root = workspace_dir(pid)
    gitops.ensure_repo(root)
    (root / "README.md").write_text("# orbit\n", encoding="utf-8")
    gitops.git(root, "add", "-A")
    gitops.git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "A03 실행 0")

    approve(client, pid, lee)   # G2 → A03 → A04 → A06 → G4 (main의 README 때문에 G3가 열리면 여기서 막힌다)
    approve(client, pid, choi)  # G4 → A05 → 완료 → PR

    # 모든 브랜치가 main에서 이어진다
    for b in ("A01/planning_agent", "A02/design_agent", "A03/code_agent", "A04/test_agent", "A05/deployer"):
        assert gitops.git(remote, "merge-base", "main", b) == main_sha, b
    files = lambda b: gitops.git(remote, "ls-tree", "-r", "--name-only", b).split()  # noqa: E731
    assert files("A01/planning_agent") == ["README.md", "docs/planning/acceptance_criteria.json", "docs/planning/brief.md", "docs/planning/planning.json"]
    assert files("A02/design_agent") == ["README.md", "docs/screen_plan/screen_plan.json", "docs/screen_plan/screens.json"]
    assert gitops.git(remote, "show", "A03/code_agent:README.md") == "# orbit"  # 겹친 파일은 작업 공간 쪽

    # 브랜치 5개에 PR (release/p{id}는 임시 A05가 올리지 않아 건너뜀). 실행 기록과 Slack 알림
    assert [h for _, h, _ in opened] == ["A01/planning_agent", "A02/design_agent", "A03/code_agent", "A04/test_agent", "A05/deployer"]
    assert {(r, b) for r, _, b in opened} == {("team/room", "main")}
    with get_connection() as conn:
        assert fetch_one(conn, "select status from runs where id = ?", (run_id,))["status"] == "done"
        step = fetch_one(conn, "select * from run_steps where run_id = ? order by id desc limit 1", (run_id,))
        notes = fetch_all(conn, "select * from notifications where event = 'pull_requests'")
    assert step["agent"] == "A05" and step["summary"] == "PR 5건 열림" and len(step["links"]) == 5
    assert all("PR 5건" in str(n["payload"]) for n in notes)
