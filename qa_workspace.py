import os
import re
import subprocess
import tarfile

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from qa_contract import QAInput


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
