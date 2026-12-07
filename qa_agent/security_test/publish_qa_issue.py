"""
발견한 취약점을 Github 이슈로 등록
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

from pathlib import Path


def publish_issue(draft: object) -> str:
    """이슈 초안 한 건을 설정된 GitHub 저장소에 발행하고 URL을 반환한다.

    draft는 title과 body 문자열을 담은 객체다. 대상 저장소, 발행 기록 경로,
    인증 토큰은 환경 변수에서 읽는다. 같은 초안에 대한 성공 기록이 있으면
    URL을 재사용한다. 발행 결과가 불분명하면 기록을 대기 상태로 두고 예외를
    발생시켜 같은 요청이 중복 실행되는 것을 막는다.
    """
    if not isinstance(draft, dict):
        raise ValueError("이슈 초안은 JSON 객체여야 합니다.")

    title = draft.get("title")
    body = draft.get("body")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("이슈 제목이 필요합니다.")
    if not isinstance(body, str) or not body.strip():
        raise ValueError("이슈 본문이 필요합니다.")

    repo = os.environ.get("QA_ISSUE_REPO", "")
    state_path = os.environ.get("QA_ISSUE_STATE_DIR")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo, flags=re.ASCII):
        raise ValueError("QA_ISSUE_REPO를 owner/repo 형식으로 설정하세요.")
    if not state_path or not os.environ.get("GH_TOKEN"):
        raise ValueError("QA_ISSUE_STATE_DIR와 GH_TOKEN을 설정하세요.")

    payload = json.dumps([repo.lower(), title, body], ensure_ascii=True)
    issue_key = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    url_pattern = re.compile(
        rf"https://github\.com/{re.escape(repo)}/issues/[1-9][0-9]*",
        flags=re.IGNORECASE,
    )

    gh = shutil.which("gh")
    if gh is None:
        raise RuntimeError("실행 환경에서 GitHub CLI를 찾을 수 없습니다.")

    state_dir = Path(state_path)
    state_dir.mkdir(parents=True, exist_ok=True)
    record = state_dir / f"{issue_key}.txt"

    try:
        with record.open("x", encoding="utf-8") as file:
            file.write("pending\n")
    except FileExistsError:
        existing_url = record.read_text(encoding="utf-8").strip()
        if url_pattern.fullmatch(existing_url):
            return existing_url
        raise RuntimeError(
            f"동일한 이슈가 처리 중이거나 발행 확인이 필요합니다. 기록 {issue_key}"
        )

    issue_body = f"{body}\n\n<!-- orbit-qa:{issue_key} -->\n"
    try:
        created = subprocess.run(
            [
                gh, "issue", "create",
                "--repo", f"github.com/{repo}",
                "--title", title,
                "--body-file", "-",
            ],
            input=issue_body.encode("utf-8"),
            env={**os.environ, "GH_PROMPT_DISABLED": "1"},
            capture_output=True,
            check=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(
            f"이슈 발행 결과를 확인해야 합니다. 기록 {issue_key}"
        ) from error

    issue_url = created.stdout.decode("utf-8", errors="replace").strip()
    if not url_pattern.fullmatch(issue_url):
        raise RuntimeError(
            f"대상 저장소의 이슈 URL을 확인하지 못했습니다. 기록 {issue_key}"
        )

    record.write_text(issue_url + "\n", encoding="utf-8")
    return issue_url


if __name__ == "__main__":
    try:
        print(publish_issue(json.load(sys.stdin.buffer)))
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(str(error))
