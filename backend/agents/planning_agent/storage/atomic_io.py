# 임시 파일을 이용한 원자적 저장과 UTF-8 JSON 출력을 제공한다.


import json
import os
import tempfile
from pathlib import Path


# 임시 파일을 기록하고 원본을 원자적으로 교체한다.
def atomic_bytes(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='wb', dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


# 문자열을 UTF-8 파일로 저장한다.
def atomic_write(path: Path, text: str):
    atomic_bytes(path, text.encode('utf-8'))


# JSON을 읽기 쉬운 문자열로 변환한다.
def json_text(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + '\n'
