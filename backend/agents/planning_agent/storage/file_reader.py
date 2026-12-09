# TXT 인코딩과 입력 크기를 검사하고 긴 원문을 겹치는 구간으로 나눈다.


from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path


SUPPORTED_SUFFIXES = {'.txt'}


# `DocumentInput`의 text · name · raw · evidence_offset · review_notes 필드와 검증 계약을 정의한다.
@dataclass(frozen=True)
class DocumentInput:
    text: str
    name: str
    raw: bytes
    evidence_offset: int
    review_notes: tuple[str, ...] = ()


# 텍스트 파일의 인코딩을 확인하고 읽는다.
def decode_text(data: bytes) -> str:
    if data.startswith((b'\xff\xfe\x00\x00', b'\x00\x00\xfe\xff')):
        return data.decode('utf-32')
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        return data.decode('utf-16')
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        try:
            return data.decode('cp949')
        except UnicodeDecodeError as exc:
            raise ValueError('텍스트 인코딩을 읽을 수 없어. UTF-8로 저장해 줘.') from exc


# 지원 문서를 읽고 입력 텍스트를 검증한다.
def read_document(filename: str) -> DocumentInput:
    requested = Path(filename).expanduser()
    path = requested.resolve()
    if not path.is_file():
        raise FileNotFoundError(f'파일을 찾을 수 없어: {path}')
    limit = 25 * 1024 * 1024
    if path.stat().st_size > limit:
        raise ValueError('25MB 이하의 파일을 사용해 줘.')
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise ValueError(f'지원하지 않는 형식이야. 지원 형식은 {", ".join(sorted(SUPPORTED_SUFFIXES))}야.')
    with path.open('rb') as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('25MB 이하의 파일을 사용해 줘.')
    original = decode_text(raw)
    text = original.strip()
    if not text or '\x00' in original:
        raise ValueError('읽을 수 있는 텍스트가 없어. 파일 형식과 인코딩을 확인해 줘.')
    return DocumentInput(text=text, name=requested.name, raw=raw,
                         evidence_offset=len(original) - len(original.lstrip()))


# 긴 입력을 겹치는 구간으로 나눈다.
def windows(text: str, size: int = 8000, overlap: int = 800) -> Iterator[tuple[int, int]]:
    start = 0
    while start < len(text):
        limit = min(start + size, len(text))
        end = limit
        if limit < len(text):
            for delimiter in ('\n\n', '\n', '. ', ' '):
                boundary = text.rfind(delimiter, start + size // 2, limit)
                if boundary >= 0:
                    end = boundary + len(delimiter)
                    break
        yield start, end
        if end == len(text):
            return
        start = end - overlap
