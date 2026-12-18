"""GitHub: 프로젝트 저장소 만들기(MCP), 게시한 커밋 확인(MCP), 협력자 초대(REST API, MCP에 초대 도구가 없다)"""

import re

import httpx

import config
from integrations.mcp_client import McpError, call_tool_http

# GitHub 저장소 이름: 영문, 숫자, - _ . 만 (100자까지). "."이나 ".."만으로 된 이름, .git으로 끝나는 이름은 안 된다
REPO_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")


def headers(readonly: bool = True) -> dict:
    if not config.GITHUB_TOKEN:
        raise McpError(".env에 GITHUB_TOKEN을 넣어주세요.")
    h = {"Authorization": f"Bearer {config.GITHUB_TOKEN}", "X-MCP-Toolsets": "repos"}
    if readonly:
        h["X-MCP-Readonly"] = "true"  # 조회만 할 때는 쓰기 도구를 아예 열지 않는다
    return h


def _call(tool: str, args: dict, readonly: bool = True):
    return call_tool_http(config.GITHUB_MCP_URL, tool, args, headers=headers(readonly))


def check_repo_name(name: str) -> str | None:
    """저장소 이름이 GitHub 규칙에 맞지 않으면 이유. 맞으면 None."""
    if not REPO_NAME.fullmatch(name) or name in (".", "..") or name.lower().endswith(".git"):
        return "저장소 이름은 영문, 숫자, -, _, . 만 쓸 수 있습니다 (100자까지)."
    return None


def create_repository(name: str, description: str = "") -> str:
    """토큰 주인 계정 아래에 저장소를 만들고 "owner/name"을 돌려준다. README 하나로 시작한다 (빈 저장소가 아니게)."""
    try:
        out = _call(
            "create_repository",
            {"name": name, "description": description, "private": config.REPOSITORY_PRIVATE, "autoInit": True},
            readonly=False,
        )
    except McpError as e:
        if "name already exists" in str(e):
            raise McpError(f"GitHub에 이미 '{name}' 저장소가 있습니다. 다른 이름을 써 주세요.") from e
        raise
    # 응답의 주소 https://github.com/owner/name 에서 owner/name을 꺼낸다
    url = (out.get("url") or out.get("html_url") or "") if isinstance(out, dict) else ""
    m = re.search(r"github\.com/([^/]+/[^/?#]+)", url)
    if not m:
        raise McpError(f"저장소는 만들었지만 주소를 알 수 없습니다: {str(out)[:200]}")
    return m.group(1).removesuffix(".git")


def commit_exists(repository: str, sha: str) -> bool:
    """repository = "owner/name". 그 SHA의 커밋이 원격 저장소에 있으면 True."""
    owner, repo = repository.split("/")

    try:
        out = _call("get_commit", {"owner": owner, "repo": repo, "sha": sha})
    except McpError as e:
        # 404·422: 그 커밋이 없음, 409: 저장소가 비어 있음 (아직 아무것도 올리지 않음)
        if any(s in str(e) for s in ("404", "No commit found", "Repository is empty")):
            return False
        raise
    return isinstance(out, dict) and out.get("sha", "").startswith(sha)

# GitHub 아이디: 영문, 숫자, 하이픈. 하이픈으로 시작하거나 끝나지 않고 39자까지
GITHUB_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")


def add_collaborator(repository: str, github_login: str) -> dict:
    """협력자로 초대. {"status": "invited"|"already"|"owner", "url": 초대 수락 주소}

    초대하면 GitHub이 그 사람의 GitHub 메일로 초대 메일을 보낸다. 7일 안에 수락해야 한다.
    개인 계정 저장소라 permission은 무시되고 모두 쓰기 권한이 된다.
    """
    if not config.GITHUB_TOKEN:
        raise McpError(".env에 GITHUB_TOKEN을 넣어주세요.")
    if not GITHUB_LOGIN.fullmatch(github_login or ""):
        raise McpError(f"GitHub 아이디 모양이 아닙니다: {github_login}")
    if github_login.lower() == repository.split("/")[0].lower():
        return {"status": "owner", "url": f"https://github.com/{repository}"}  # 저장소 주인은 초대할 필요가 없다
    try:
        r = httpx.put(
            f"https://api.github.com/repos/{repository}/collaborators/{github_login}",
            headers={"Authorization": f"Bearer {config.GITHUB_TOKEN}", "Accept": "application/vnd.github+json"},
            json={"permission": "push"}, timeout=20,
        )
    except httpx.HTTPError as e:
        raise McpError(f"{github_login} 초대 실패: GitHub에 연결하지 못했습니다 ({type(e).__name__})") from e
    if r.status_code == 201:
        return {"status": "invited", "url": r.json().get("html_url") or f"https://github.com/{repository}/invitations"}
    if r.status_code == 204:
        return {"status": "already", "url": f"https://github.com/{repository}"}
    try:
        message = r.json().get("message", "")
    except ValueError:
        message = r.text[:200]
    if r.status_code == 404:
        message = "없는 GitHub 아이디이거나 저장소에 접근할 수 없습니다"
    raise McpError(f"{github_login} 초대 실패: {r.status_code} {message}")


def _issue_headers() -> dict:
    token = config.GITHUB_PUSH_TOKEN or config.GITHUB_TOKEN  # 이슈를 만들 권한(Issues 쓰기)이 있는 토큰
    if not token:
        raise McpError(".env에 GITHUB_PUSH_TOKEN 또는 GITHUB_TOKEN을 넣어주세요.")
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


MARKER = re.compile(r"<!-- (.+?) -->")  # 이슈 본문 끝의 표시 (결함 이름에 빈칸이 있을 수 있다)


def qa_issues(repository: str, prefix: str) -> dict[str, dict]:
    """본문에 '<!-- {prefix}... -->' 표시가 있는 이슈(열림·닫힘 모두). {표시: {"number", "url", "state"}}

    QA가 이슈를 두 번 올리지 않고, 고쳐진 결함의 이슈를 닫으려고 쓴다. 목록은 한 번에 읽는다 (최대 1000개).
    """
    found = {}
    for page in range(1, 11):
        r = httpx.get(
            f"https://api.github.com/repos/{repository}/issues",
            headers=_issue_headers(), params={"state": "all", "per_page": 100, "page": page}, timeout=20,
        )
        if r.status_code != 200:
            raise McpError(f"이슈 목록을 읽지 못했습니다: {r.status_code} {r.text[:200]}")
        items = r.json()
        for it in items:
            if "pull_request" in it:
                continue
            for marker in MARKER.findall(it.get("body") or ""):
                if marker.startswith(prefix) and marker not in found:
                    found[marker] = {"number": it["number"], "url": it["html_url"], "state": it["state"]}
        if len(items) < 100:
            break
    return found


def comment_issue(repository: str, number: int, body: str) -> None:
    try:
        r = httpx.post(
            f"https://api.github.com/repos/{repository}/issues/{number}/comments",
            headers=_issue_headers(), json={"body": body}, timeout=20,
        )
    except httpx.HTTPError as e:
        raise McpError(f"이슈 #{number}에 댓글을 달지 못했습니다: GitHub에 연결하지 못했습니다 ({type(e).__name__})") from e
    if r.status_code != 201:
        raise McpError(f"이슈 #{number}에 댓글을 달지 못했습니다: {r.status_code} {r.text[:200]}")


def set_issue_state(repository: str, number: int, state: str, comment: str | None = None) -> None:
    """이슈를 닫거나("closed") 다시 연다("open"). comment가 있으면 먼저 댓글을 단다.

    댓글은 덧붙이는 설명이라, 댓글을 달지 못해도(토큰에 댓글 권한이 없는 등) 상태는 바꾼다.
    """
    if comment:
        try:
            comment_issue(repository, number, comment)
        except McpError:
            pass
    body = {"state": state} | ({"state_reason": "completed"} if state == "closed" else {})
    try:
        r = httpx.patch(
            f"https://api.github.com/repos/{repository}/issues/{number}", headers=_issue_headers(), json=body, timeout=20,
        )
    except httpx.HTTPError as e:
        raise McpError(f"이슈 #{number} 상태를 바꾸지 못했습니다: GitHub에 연결하지 못했습니다 ({type(e).__name__})") from e
    if r.status_code != 200:
        raise McpError(f"이슈 #{number} 상태를 바꾸지 못했습니다: {r.status_code} {r.text[:200]}")


def create_issue(repository: str, title: str, body: str) -> str:
    """repository = "owner/name"에 이슈를 만들고 주소를 돌려준다."""
    try:
        r = httpx.post(
            f"https://api.github.com/repos/{repository}/issues",
            headers=_issue_headers(), json={"title": title[:250], "body": body}, timeout=20,
        )
    except httpx.HTTPError as e:
        raise McpError(f"이슈를 만들지 못했습니다: GitHub에 연결하지 못했습니다 ({type(e).__name__})") from e
    if r.status_code != 201:
        raise McpError(f"이슈를 만들지 못했습니다: {r.status_code} {r.text[:200]}")
    return r.json()["html_url"]


def create_release(repository: str, tag: str, sha: str, name: str, body: str) -> dict:
    """sha 커밋에 tag 태그를 달고 릴리스를 만든다. 같은 태그의 릴리스가 이미 있으면 그것을 돌려준다 (다시 시도).
    돌려주는 값은 GitHub 릴리스 그대로 (html_url, upload_url, assets 등)."""
    base = f"https://api.github.com/repos/{repository}/releases"
    r = httpx.post(base, headers=_issue_headers(), timeout=30,
                   json={"tag_name": tag, "target_commitish": sha, "name": name, "body": body})
    if r.status_code == 422:  # 이미 있는 태그
        found = httpx.get(f"{base}/tags/{tag}", headers=_issue_headers(), timeout=20)
        if found.status_code == 200:
            return found.json()
    if r.status_code != 201:
        raise McpError(f"릴리스를 만들지 못했습니다: {r.status_code} {r.text[:200]}")
    return r.json()


def upload_release_asset(release: dict, filename: str, content: bytes, label: str | None = None) -> None:
    """릴리스에 PDF 파일을 붙인다. 같은 이름의 파일이 이미 있으면 건너뛴다.

    GitHub는 파일 이름의 한글을 지운다. 이름은 영문으로 주고 한글은 label(목록에 보이는 이름)로 준다.
    """
    if any(a.get("name") == filename for a in release.get("assets") or []):
        return
    url = release["upload_url"].split("{", 1)[0]  # ".../assets{?name,label}" 꼴
    params = {"name": filename, **({"label": label} if label else {})}
    r = httpx.post(url, headers={**_issue_headers(), "Content-Type": "application/pdf"},
                   params=params, content=content, timeout=60)
    if r.status_code != 201:
        raise McpError(f"릴리스 파일({filename})을 올리지 못했습니다: {r.status_code} {r.text[:200]}")


def default_branch(repository: str) -> str:
    """저장소의 기본 브랜치 이름 (보통 main). PR의 받는 쪽으로 쓴다."""
    try:
        r = httpx.get(f"https://api.github.com/repos/{repository}", headers=_issue_headers(), timeout=20)
    except httpx.HTTPError as e:
        raise McpError(f"저장소 정보를 읽지 못했습니다: GitHub에 연결하지 못했습니다 ({type(e).__name__})") from e
    if r.status_code != 200:
        raise McpError(f"저장소 정보를 읽지 못했습니다: {r.status_code} {r.text[:200]}")
    return r.json()["default_branch"]


def open_pull_request(repository: str, head: str, base: str, title: str, body: str) -> dict:
    """head 브랜치 → base 브랜치 PR을 연다. 병합은 하지 않는다 (사람이 검토하고 병합한다).

    status: opened(새로 엶) / already(이미 열려 있음) / nothing(올릴 커밋이 없음) / no_branch(브랜치가 없음)
    토큰에 Pull requests 쓰기 권한이 있어야 한다.
    """
    h = _issue_headers()
    try:
        r = httpx.post(
            f"https://api.github.com/repos/{repository}/pulls", headers=h,
            json={"title": title[:250], "head": head, "base": base, "body": body}, timeout=20,
        )
        if r.status_code == 201:
            return {"branch": head, "status": "opened", "url": r.json()["html_url"], "number": r.json()["number"]}
        if r.status_code == 422 and "already exists" in r.text:
            owner = repository.split("/")[0]
            g = httpx.get(
                f"https://api.github.com/repos/{repository}/pulls", headers=h,
                params={"head": f"{owner}:{head}", "base": base, "state": "open"}, timeout=20,
            )
            items = g.json() if g.status_code == 200 else []
            return {"branch": head, "status": "already", "url": items[0]["html_url"] if items else None,
                    "number": items[0]["number"] if items else None}
    except httpx.HTTPError as e:
        raise McpError(f"{head} PR을 만들지 못했습니다: GitHub에 연결하지 못했습니다 ({type(e).__name__})") from e
    if r.status_code == 422 and "No commits between" in r.text:
        return {"branch": head, "status": "nothing", "url": None}
    if r.status_code == 422 and '"field":"head"' in r.text.replace(" ", ""):
        return {"branch": head, "status": "no_branch", "url": None}
    raise McpError(f"{head} PR을 만들지 못했습니다: {r.status_code} {r.text[:200]}")


def pull_request_state(repository: str, number: int) -> str:
    """PR 상태: merged(병합됨) / open / closed(병합하지 않고 닫힘)"""
    try:
        r = httpx.get(f"https://api.github.com/repos/{repository}/pulls/{number}", headers=_issue_headers(), timeout=20)
    except httpx.HTTPError as e:
        raise McpError(f"PR #{number}을 읽지 못했습니다: GitHub에 연결하지 못했습니다 ({type(e).__name__})") from e
    if r.status_code != 200:
        raise McpError(f"PR #{number}을 읽지 못했습니다: {r.status_code} {r.text[:200]}")
    pr = r.json()
    return "merged" if pr.get("merged") else pr["state"]


def merge_pull_request(repository: str, number: int, title: str) -> str:
    """PR을 병합 커밋으로 병합하고 병합 커밋 SHA를 돌려준다.

    병합 커밋(merge)을 쓰는 까닭: 브랜치의 커밋이 그대로 main에 들어가서, 같은 커밋을 가진 다른 PR을
    GitHub이 병합된 것으로 표시한다. 충돌이 있거나 저장소 규칙(리뷰 필수 등)에 막히면 McpError.
    """
    try:
        r = httpx.put(
            f"https://api.github.com/repos/{repository}/pulls/{number}/merge", headers=_issue_headers(),
            json={"merge_method": "merge", "commit_title": title[:250]}, timeout=30,
        )
    except httpx.HTTPError as e:
        raise McpError(f"PR #{number}을 병합하지 못했습니다: GitHub에 연결하지 못했습니다 ({type(e).__name__})") from e
    if r.status_code == 200:
        return r.json()["sha"]
    raise McpError(f"PR #{number}을 병합하지 못했습니다: {r.status_code} {r.text[:200]}")


def branch_contained(repository: str, base: str, head: str) -> bool:
    """head 브랜치의 커밋이 모두 base에 들어 있으면 True (병합할 것이 없다)."""
    try:
        r = httpx.get(f"https://api.github.com/repos/{repository}/compare/{base}...{head}", headers=_issue_headers(), timeout=20)
    except httpx.HTTPError as e:
        raise McpError(f"{head}를 {base}와 비교하지 못했습니다: GitHub에 연결하지 못했습니다 ({type(e).__name__})") from e
    if r.status_code != 200:
        raise McpError(f"{head}를 {base}와 비교하지 못했습니다: {r.status_code} {r.text[:200]}")
    return r.json()["ahead_by"] == 0
