"""A05 배포: G4에서 승인한 커밋을 GitHub에 올리고(git_push) 이 서버의 Docker 테스트 환경에 띄운다(deploy_local).

- 모델은 쓰지 않는다. 할 일이 정해져 있다.
- 저장소·브랜치는 A05가 정하지 않는다. workspace 서버가 G4 승인 내용에서 꺼내 쓴다.
- USE_WORKSPACE=true면 workspace 서버(HTTP)로, 아니면 같은 함수를 이 프로세스에서 직접 부른다.
  어느 쪽이든 승인 검사와 tool_calls 기록은 똑같이 거친다.
"""

import config
from integrations import github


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

    return {
        "pushed_sha": sha,
        "deployment_id": dep["deployment_id"],
        "deployment_url": dep["deployment_url"],
        "summary": ", ".join(done),
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }