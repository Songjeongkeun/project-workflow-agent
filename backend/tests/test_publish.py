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


def _run_with_repository(client, monkeypatch, tmp_path, opened: list | None = None):  # noqa: F811
    """프로젝트 저장소(team/room)가 있는 프로젝트로 실행 하나를 배포까지 끝낸다.

    GitHub 대신 폴더 저장소를 쓰고, 저장소를 만들 때처럼 main에 README 커밋이 하나 있다.
    PR은 GitHub처럼 흉내 낸다: 브랜치가 없으면 no_branch, 이력이 이어지지 않으면 거절.
    """
    from db import get_connection, update
    from integrations import github
    from integrations.mcp_client import McpError
    from test_api import login, ok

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
    monkeypatch.setattr(config, "SLACK_CHANNEL_ID", "CTEST")  # PR 알림이 쌓이는지 보려고 (보내지는 않는다)
    opened = [] if opened is None else opened  # (저장소, head, base). PR 번호는 순서 + 1

    def open_pr(repository, head, base, title, body):
        try:
            gitops.git(remote, "rev-parse", "--verify", f"refs/heads/{head}")
        except RuntimeError:
            return {"branch": head, "status": "no_branch", "url": None}
        try:
            gitops.git(remote, "merge-base", base, head)
        except RuntimeError:
            raise McpError(f"{head}: no history in common")
        opened.append((repository, head, base))
        n = len(opened)
        return {"branch": head, "status": "opened", "url": f"https://github.com/{repository}/pull/{n}", "number": n}

    monkeypatch.setattr(github, "open_pull_request", open_pr)

    def develop(ctx):  # 작업 공간에 실제 커밋을 만든다
        root = workspace_dir(ctx["project_id"])
        (root / "app.py").write_text("print(1)\n", encoding="utf-8")
        gitops.git(root, "add", "-A")
        gitops.git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "code")
        return {**stubs.develop(ctx), "candidate_sha": gitops.git(root, "rev-parse", "HEAD")}

    monkeypatch.setitem(AGENTS, "develop", develop)

    # test_agent_screen.start와 같고, 기획 확정 전에 저장소를 정한다
    kim, lee, park, choi = (login(client, u) for u in ("kim", "lee", "park", "choi"))
    pid = ok(client.post("/api/projects", json={"name": "회의실 예약"}, headers=kim), 201)["id"]
    with get_connection() as conn:
        update(conn, "projects", pid, repository="team/room")
    from conftest import write_planning_pdf

    write_planning_pdf(config.DATA_DIR, pid)  # A01이 만드는 기획서 PDF (Notion에도 붙는다)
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
    return remote, main_sha, opened, run_id


def _last_step_and_notes(run_id):
    from db import fetch_all, get_connection

    with get_connection() as conn:
        assert fetch_one(conn, "select status from runs where id = ?", (run_id,))["status"] == "done"
        step = fetch_one(conn, "select * from run_steps where run_id = ? order by id desc limit 1", (run_id,))
        notes = fetch_all(conn, "select * from notifications where event = 'pull_requests'")
    return step, notes


def test_branches_build_on_main_and_get_pull_requests(client, monkeypatch, tmp_path):  # noqa: F811
    """프로젝트 저장소: 코드와 문서 브랜치가 main 위에 쌓이고, 배포가 끝나면 브랜치마다 PR을 연다 (병합은 사람이)."""
    remote, main_sha, opened, run_id = _run_with_repository(client, monkeypatch, tmp_path)

    # 모든 브랜치가 main에서 이어진다
    for b in ("A01/planning_agent", "A02/design_agent", "A03/code_agent", "A04/test_agent", "A05/deployer"):
        assert gitops.git(remote, "merge-base", "main", b) == main_sha, b
    files = lambda b: gitops.git(remote, "-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", b).split()  # noqa: E731
    assert files("A01/planning_agent") == ["README.md", "docs/planning/acceptance_criteria.json", "docs/planning/brief.md",
                                           "docs/planning/planning.json", "docs/planning/기획서.pdf"]
    assert gitops.git(remote, "show", "A01/planning_agent:docs/planning/기획서.pdf") == "%PDF-1.4 plan"
    assert files("A02/design_agent") == ["README.md", "docs/screen_plan/screen_plan.json", "docs/screen_plan/screens.json"]
    assert gitops.git(remote, "show", "A03/code_agent:README.md") == "# orbit"  # 겹친 파일은 작업 공간 쪽

    # 브랜치 5개에 PR (release/p{id}는 임시 A05가 올리지 않아 건너뜀). 실행 기록과 Slack 알림
    assert [h for _, h, _ in opened] == ["A01/planning_agent", "A02/design_agent", "A03/code_agent", "A04/test_agent", "A05/deployer"]
    assert {(r, b) for r, _, b in opened} == {("team/room", "main")}
    assert gitops.git(remote, "rev-parse", "main") == main_sha  # 자동 병합이 꺼져 있으면 main은 그대로
    step, notes = _last_step_and_notes(run_id)
    assert step["agent"] == "A05" and step["summary"] == "PR 5건 열림" and len(step["links"]) == 5
    [note] = notes
    assert "PR 5건" in note["payload"]["text"] and "검토한 뒤 병합" in note["payload"]["text"]


def test_auto_merge_puts_everything_on_main(client, monkeypatch, tmp_path):  # noqa: F811
    """ORBIT_AUTO_MERGE_PRS=true: 연 PR을 코드(배포에 가까운 커밋)부터 병합하고, 같은 커밋이 든 PR은 함께 병합된 것으로 본다."""
    from integrations import github

    monkeypatch.setattr(config, "AUTO_MERGE_PRS", True)
    remote = tmp_path / "remote.git"  # _run_with_repository가 만드는 폴더 저장소
    opened, merged, calls = [], set(), []

    def contained(branch):
        try:
            gitops.git(remote, "merge-base", "--is-ancestor", f"refs/heads/{branch}", "refs/heads/main")
            return True
        except RuntimeError:
            return False

    def branch_of(number):
        return opened[number - 1][1]

    def state(repository, number):  # GitHub처럼: 브랜치 커밋이 main에 들어가면 병합된 PR로 바뀐다
        return "merged" if number in merged or contained(branch_of(number)) else "open"

    def merge(repository, number, title):  # 폴더 저장소에서 병합 커밋을 만들어 main에 올린다
        calls.append(branch_of(number))
        work = tmp_path / f"merge{number}"
        gitops.git(tmp_path, "clone", "-q", "-b", "main", str(remote), str(work))
        gitops.git(work, "-c", "user.name=t", "-c", "user.email=t@t", "merge", "--no-ff", "-m", title, f"origin/{branch_of(number)}")
        gitops.git(work, "push", "-q", "origin", "main")
        merged.add(number)
        return gitops.git(work, "rev-parse", "HEAD")

    monkeypatch.setattr(github, "pull_request_state", state)
    monkeypatch.setattr(github, "merge_pull_request", merge)
    monkeypatch.setattr(github, "branch_contained", lambda repository, base, head: contained(head))

    _, _, _, run_id = _run_with_repository(client, monkeypatch, tmp_path, opened)

    # A05를 먼저 병합하면 같은 커밋인 A04, 그 앞 커밋인 A03은 함께 병합된다. 그다음 문서
    assert calls == ["A05/deployer", "A01/planning_agent", "A02/design_agent"]
    files = set(gitops.git(remote, "ls-tree", "-r", "--name-only", "main").split())
    assert {"app.py", "docs/planning/planning.json", "docs/screen_plan/screen_plan.json"} <= files
    for b in ("A01/planning_agent", "A02/design_agent", "A03/code_agent", "A04/test_agent", "A05/deployer"):
        assert contained(b), b
    step, notes = _last_step_and_notes(run_id)
    assert step["summary"] == "PR 5건 열림 · main에 병합 5건" and step["error"] is None
    [note] = notes
    assert "main에 병합했습니다" in note["payload"]["text"] and "다른 PR로 함께 병합됨" in note["payload"]["text"]


def test_auto_merge_failure_leaves_pr_open(client, monkeypatch, tmp_path):  # noqa: F811
    """병합이 거절되면(충돌, 리뷰 필수 규칙 등) PR은 열어 두고 실행 기록과 Slack에 남긴다. 실행은 done."""
    from integrations import github
    from integrations.mcp_client import McpError

    monkeypatch.setattr(config, "AUTO_MERGE_PRS", True)
    monkeypatch.setattr(publish.time, "sleep", lambda s: None)
    monkeypatch.setattr(github, "pull_request_state", lambda repository, number: "open")
    monkeypatch.setattr(github, "branch_contained", lambda repository, base, head: False)

    def refuse(repository, number, title):
        raise McpError(f"PR #{number}을 병합하지 못했습니다: 405 At least 1 approving review is required")

    monkeypatch.setattr(github, "merge_pull_request", refuse)
    remote, main_sha, _, run_id = _run_with_repository(client, monkeypatch, tmp_path)

    assert gitops.git(remote, "rev-parse", "main") == main_sha
    step, notes = _last_step_and_notes(run_id)
    assert step["summary"] == "PR 5건 열림 · main에 병합 0건, 병합 못 함 5건"
    assert "approving review" in step["error"]
    [note] = notes
    assert "병합하지 못한 PR을 확인" in note["payload"]["text"]


def test_qa_report_goes_to_qa_branch_and_gets_pull_request(client, monkeypatch, tmp_path):  # noqa: F811
    """A06이 만든 QA 보고서 PDF는 A06/qa_agent 브랜치의 docs/qa/QA_보고서.pdf로 main 위에 올라가고, 배포 뒤 PR도 열린다."""
    report = tmp_path / "qa" / "회의실_exploratory_qa.pdf"
    report.parent.mkdir()
    report.write_bytes(b"%PDF-1.4 qa")

    def qa(ctx, sha):
        return {**stubs.qa(ctx, sha), "report_path": str(report), "summary": "QA 결함 0건"}

    monkeypatch.setitem(AGENTS, "qa", qa)
    remote, main_sha, opened, run_id = _run_with_repository(client, monkeypatch, tmp_path)

    branch = "A06/qa_agent"
    assert gitops.git(remote, "merge-base", "main", branch) == main_sha
    files = gitops.git(remote, "-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", branch).split()
    assert files == ["README.md", "docs/qa/QA_보고서.pdf"]
    assert gitops.git(remote, "show", f"{branch}:docs/qa/QA_보고서.pdf") == "%PDF-1.4 qa"
    assert f"실행 {run_id}" in gitops.git(remote, "log", "-1", "--format=%s", branch)
    assert branch in [h for _, h, _ in opened]


def test_no_qa_report_means_no_qa_branch(client, monkeypatch, tmp_path):  # noqa: F811
    """QA 보고서를 만들지 못했으면(report_path 없음) A06 브랜치를 올리지 않는다."""
    remote, _, opened, _ = _run_with_repository(client, monkeypatch, tmp_path)
    assert "A06/qa_agent" not in gitops.git(remote, "branch", "--format=%(refname:short)").split()
    assert "A06/qa_agent" not in [h for _, h, _ in opened]


def test_design_branch_gets_figma_screen_images(client, monkeypatch, tmp_path):  # noqa: F811
    """FIGMA_TOKEN이 있으면 A02 브랜치에 화면 그림(2배 PNG)을 screens/ 아래로 같이 올린다. 받지 못한 그림만 빠진다."""
    from integrations import figma
    from services import agent_screen, artifacts

    remote = tmp_path / "remote.git"
    remote.mkdir()
    gitops.git(remote, "init", "--bare")
    monkeypatch.setattr(config, "PUBLISH_BRANCHES", True)
    monkeypatch.setattr(config, "DEPLOY_REPOSITORY", "team/demo")
    monkeypatch.setattr(config, "WORKSPACE_ROOT", tmp_path / "ws")
    monkeypatch.setattr(config, "FIGMA_TOKEN", "test-token")
    monkeypatch.setattr(publish, "_remote", lambda repository: str(remote))
    monkeypatch.setattr(publish, "_push", lambda root, sha, repo, branch: gitops.git(root, "push", "--force", str(remote), f"{sha}:refs/heads/{branch}"))

    scales = []

    def images(conn, project_id, scale=1):  # 화면마다 그림 주소 하나, 그리고 받지 못하는 그림 하나
        scales.append(scale)
        screens = artifacts.read_json(artifacts.latest(conn, project_id, "screen_plan"), "screen_plan.json")["screens"]
        return {**{s["screen_id"]: f"https://img/{s['screen_id']}" for s in screens}, "SCR-999": "https://img/fail/SCR-999"}

    def download(url):
        if "/fail/" in url:
            raise OSError("만료된 주소")
        return f"png:{url}".encode()

    monkeypatch.setattr(agent_screen, "figma_images", images)
    monkeypatch.setattr(figma, "download", download)
    pid, kim, lee, _, _ = start(client)
    from db import get_connection

    with get_connection() as conn:
        screens = artifacts.read_json(artifacts.latest(conn, pid, "screen_plan"), "screen_plan.json")["screens"]
    publish.publish(pid, "A02")

    branch = f"p{pid}/A02/design_agent"
    tree = gitops.git(remote, "-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", branch).split("\n")  # 한글 이름을 그대로
    expected = [f"screens/{publish._safe_name(s['screen_id'] + '_' + s['name'])}.png" for s in screens]
    assert scales and set(scales) == {2}
    assert [t for t in tree if t.startswith("screens/")] == sorted(expected)
    assert "screen_plan.json" in tree
    first = screens[0]["screen_id"]
    assert gitops.git(remote, "show", f"{branch}:{expected[0]}") == f"png:https://img/{first}"


def test_safe_name_replaces_characters_files_cannot_use():
    assert publish._safe_name('SCR-001_목록/상세: "보기"?') == "SCR-001_목록_상세_ _보기__"
    assert publish._safe_name(" . ") == "screen"
