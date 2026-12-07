"""
검사할 프로그램의 작업 공간 준비
"""
import os
import re
import subprocess
import tarfile

from urllib.parse import urlsplit
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from qa_contract import QAInput


# 프로젝트 문서 파일 형식
CONTEXT_EXTENSIONS = {
    ".json",
    ".txt",
    ".md"
}

# 탐색 대상에서 제외할 폴더
EXCLUDED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "dist",
    "build"
}


def discover_context_files(
    workspace: Path
) -> list[Path]:
    """프로젝트 내 문서 후보 파일 탐색"""
    context_files = []

    for root, dirs, files in os.walk(workspace):
        dirs[:] = [
            name for name in dirs
            if name not in EXCLUDED_DIRS
        ]
        for name in files:
            path = Path(root) / name
            if path.is_symlink():
                continue
            if path.suffix.lower() in CONTEXT_EXTENSIONS:
                context_files.append(path)

    return sorted(context_files)


def validate_repository_url(repo_url: str) -> str:
    """검사 대상 GitHub 저장소 주소 검증"""
    repo_url = repo_url.strip()
    parsed = urlsplit(repo_url)

    if parsed.scheme != "https":
        raise ValueError("HTTPS 형식의 GitHub 주소가 필요합니다.")
    if parsed.netloc.lower() != "github.com":
        raise ValueError("GitHub 저장소 주소만 사용할 수 있습니다.")
    if parsed.query or parsed.fragment:
        raise ValueError("저장소 기본 주소를 입력하세요.")

    path = parsed.path.rstrip("/")

    if not re.fullmatch(r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", path):
        raise ValueError("올바른 GitHub 저장소 주소가 아닙니다.")
    if any(part in (".", "..") for part in path.split("/")):
        raise ValueError("잘못된 저장소 경로입니다.")

    return f"https://github.com{path}"


def run_git(
    args: list[str],
    timeout_seconds: int = 120
) -> str:
    """Git 명령어 실행 및 결과 반환"""
    try:
        result = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=True,
            env={
                **os.environ,
                "GIT_TERMINAL_PROMPT": "0"
            }
        )
        return result.stdout.strip()

    except subprocess.TimeoutExpired as error:
        raise RuntimeError("Git 명령 실행 시간이 초과되었습니다.") from error
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"Git 명령 실행 실패: {error.stderr}") from error
    except FileNotFoundError as error:
        raise RuntimeError("Git이 설치되어 있지 않습니다.") from error


@contextmanager
def prepare_repository(
    repo_url: str,
    tested_sha: str,
    timeout_seconds: int = 120
) -> Iterator[Path]:
    """GitHub 저장소를 검사 대상 커밋으로 준비"""
    repo_url = validate_repository_url(repo_url)

    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tested_sha):
        raise ValueError("전체 Git 커밋 SHA가 필요합니다.")

    with TemporaryDirectory(prefix="security-qa-") as temp:
        workspace = Path(temp) / "repository"
        print("[GitHub 저장소 다운로드 중]")

        run_git(
            [
                "clone",
                "--no-checkout",
                "--",
                repo_url,
                str(workspace)
            ],
            timeout_seconds
        )
        print("[검사 대상 커밋 확인 중]")

        run_git(
            [
                "-C", str(workspace),
                "checkout", "--detach", tested_sha
            ],
            timeout_seconds
        )

        current_sha = run_git(
            [
                "-C", str(workspace),
                "rev-parse", "HEAD"
            ],
            timeout_seconds
        )

        if current_sha != tested_sha:
            raise RuntimeError(
                "검사 대상 커밋이 일치하지 않습니다."
            )

        print(f"[저장소 준비 완료] {workspace}")
        yield workspace
    print("[임시 작업 공간 정리 완료]")


@contextmanager
def prepare_qa_workspace(
    request: QAInput,
    runtime_files: set[str],
) -> Iterator[Path]:
    """A04가 검증한 커밋에서 지정한 실행 파일을 임시 폴더에 꺼낸다.

    runtime_files에는 docker-compose.yml과 실행에 필요한 파일의 저장소 기준
    상대 경로를 넣는다. 생성한 폴더의 경로를 제공하며, with 블록이 끝나면
    임시 폴더를 정리한다. SHA나 파일 목록이 유효하지 않으면 예외를 발생시킨다.
    """
    inputs = request["inputs"]
    tested_sha = inputs["tested_sha"]

    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tested_sha):
        raise ValueError("A04가 검증한 전체 Git 커밋 SHA가 필요합니다.")
    if "docker-compose.yml" not in runtime_files:
        raise ValueError("실행 파일 목록에 docker-compose.yml을 포함하세요.")

    allowed_env = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"}
    git_env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in allowed_env
    }
    git_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

    with TemporaryDirectory(prefix=f"qa-{request['run_id']}-") as temp:
        workspace = Path(temp)
        with TemporaryFile() as archive_file:
            subprocess.run(
                [
                    "git", "--no-replace-objects",
                    "-C", inputs["repository_path"],
                    "archive", "--format=tar", f"{tested_sha}^{{commit}}"
                ],
                env=git_env,
                stdout=archive_file,
                check=True,
                timeout=request["constraints"]["timeout_seconds"]
            )
            archive_file.seek(0)

            with tarfile.open(fileobj=archive_file, mode="r:") as archive:
                members = {
                    member.name: member
                    for member in archive
                    if member.name in runtime_files
                }
                missing = runtime_files - members.keys()
                if missing:
                    raise ValueError(
                        f"커밋에서 실행 파일을 찾을 수 없습니다. {sorted(missing)}"
                    )

                if any(not member.isfile() for member in members.values()):
                    raise ValueError("실행 파일 목록에는 일반 파일 경로만 지정하세요.")

                archive.extractall(workspace, members=members.values(), filter="data")

        yield workspace
