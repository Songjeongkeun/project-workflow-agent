"""A05 배포: G4에서 승인한 커밋을 GitHub에 올리고(git_push) 이 서버의 Docker 테스트 환경에 띄운다(deploy_local).

- 모델은 쓰지 않는다. 할 일이 정해져 있다.
- 띄운 뒤 서비스가 실제로 응답하는지, 승인한 커밋이 떠 있는지 직접 확인한다 (check_deployment).
  완료 조건은 배포 전에 A04가 같은 커밋으로 검사했으므로 배포 뒤에 다시 검사하지 않는다.
- 저장소·브랜치는 A05가 정하지 않는다. workspace 서버가 G4 승인 내용에서 꺼내 쓴다.
- USE_WORKSPACE=true면 workspace 서버(HTTP)로, 아니면 같은 함수를 이 프로세스에서 직접 부른다.
  어느 쪽이든 승인 검사와 tool_calls 기록은 똑같이 거친다.
"""

import time

import httpx

import config
from integrations import github

CHECK_INTERVAL = 3  # 응답을 다시 물어보는 간격(초)


def _tool(run_id: int, name: str, sha: str) -> dict:
    if config.USE_WORKSPACE:
        from integrations.workspace import Workspace

        ws = Workspace(run_id, "A05")
        return ws.push(sha) if name == "git_push" else ws.deploy_local(sha)

    from workspace_server import server  # @mcp.tool()은 원래 함수를 그대로 돌려주므로 바로 부를 수 있다

    out = getattr(server, name)(run_id, "A05", sha)
    if not out.get("ok"):
        raise Exception(f"{name} {'거부' if out.get('denied') else '실패'}: {out.get('reason')}")
    return out


def deploy(ctx: dict, sha: str) -> dict:
    run_id = ctx["run_id"]
    done = []

    # P01~P02 게시: 재배포는 이미 올라간 커밋이라 건너뛴다 (guards.check_push도 거부한다)
    if not ctx["redeploy"]:
        pushed = _tool(run_id, "git_push", sha)
        # git 응답만 믿지 않고 GitHub에 그 커밋이 실제로 있는지 다시 확인
        if not github.commit_exists(pushed["repository"], sha):
            raise Exception(f"{pushed['repository']}에서 커밋 {sha[:12]}을 찾지 못했습니다.")
        done.append(f"{pushed['repository']} {pushed['branch']} 브랜치에 {sha[:12]} 게시")

    # P03 배포: 저장소 최상위 docker-compose.yml로 테스트 환경을 띄운다
    dep = _tool(run_id, "deploy_local", sha)
    done.append(f"테스트 환경 {dep['deployment_url']}에 배포")

    # 배포 확인: 띄운 서비스가 응답하고 승인한 커밋이 떠 있어야 끝난다
    checks = check_deployment(dep["deployment_url"], sha)
    failed = [c["detail"] for c in checks if c["result"] == "fail"]
    if failed:
        raise Exception(f"{dep['deployment_url']}에 배포했지만 확인하지 못했습니다: " + "; ".join(failed))
    check = ", ".join(c["detail"] for c in checks)
    done.append(check)

    return {
        "pushed_sha": sha,
        "deployment_id": dep["deployment_id"],
        "deployment_url": dep["deployment_url"],
        "check": check,
        "summary": ", ".join(done),
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }

def _get(url: str) -> tuple[int | None, str]:
    """(상태 코드, 본문 앞부분). 연결하지 못하면 (None, 오류)."""
    try:
        r = httpx.get(url, timeout=5, follow_redirects=True)
        return r.status_code, r.text[:300]
    except httpx.HTTPError as e:
        return None, type(e).__name__


def _home(status: int | None, body: str) -> dict:
    if status is not None and status < 400:
        return {"name": "home", "result": "pass", "detail": f"첫 화면 응답 {status}"}
    return {"name": "home", "result": "fail", "detail": f"첫 화면 응답 {status}" if status else f"첫 화면 연결 안 됨 ({body})"}


def _version(status: int | None, body: str, sha: str) -> dict:
    # /version을 만들지 않은 예전 프로젝트는 첫 화면만 본다 (화면 앱은 없는 주소에도 첫 화면 HTML을 줄 수 있다)
    if status == 404 or (status == 200 and body.lstrip().startswith("<")):
        return {"name": "version", "result": "skipped", "detail": "/version 없음, 커밋 확인 생략"}
    if status == 200 and sha[:7] in body:
        return {"name": "version", "result": "pass", "detail": f"커밋 {sha[:7]} 확인"}
    if status == 200:
        return {"name": "version", "result": "fail", "detail": f"/version이 다른 커밋을 알려 줌 ({body.strip()[:60]})"}
    return {"name": "version", "result": "fail", "detail": f"/version 응답 {status}" if status else "/version 연결 안 됨"}


def check_deployment(url: str, sha: str) -> list[dict]:
    """첫 화면(/)이 400 미만으로 응답하고, /version이 승인한 커밋(sha)을 알려 주는지 본다.
    컨테이너가 뜨는 데 시간이 걸리고 잠깐 예전 버전이 응답할 수 있어, 통과할 때까지 DEPLOY_CHECK_SECONDS 동안 다시 묻는다.
    돌려주는 항목: {"name": home|version, "result": pass|fail|skipped, "detail"}"""
    base = url.rstrip("/")
    deadline = time.monotonic() + config.DEPLOY_CHECK_SECONDS
    while True:
        checks = [_home(*_get(base + "/")), _version(*_get(base + "/version"), sha)]
        if all(c["result"] != "fail" for c in checks) or time.monotonic() >= deadline:
            return checks
        time.sleep(CHECK_INTERVAL)
