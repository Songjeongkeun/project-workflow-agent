"""입력 파일(txt/md/pdf)에서 텍스트를 읽는다."""
from __future__ import annotations

from collections import Counter
from pathlib import Path

from extractor import ExtractionError

MIN_PDF_CHARS = 30  # 이보다 적으면 글자가 없는 PDF(스캔본 등)로 본다


def strip_repeated_lines(lines_by_page: list[list[str]]) -> list[list[str]]:
    """모든 쪽에 반복되는 머리글·바닥글을 지운다 (쪽 번호만 다른 줄 포함). 3쪽 이상일 때만 적용.

    '쪽'을 세는 것이지 줄을 세는 것이 아니다: 한 쪽 안에 FEAT-001, FEAT-002처럼 숫자만 다른 줄이
    여러 개 있어도 그 쪽은 한 번만 센다. (예전에는 줄 수로 세서 기능 ID 줄이 통째로 지워졌다.)
    """
    n = len(lines_by_page)
    if n < 3:
        return lines_by_page

    def norm(ln: str) -> str:
        return "".join(ch for ch in ln if not ch.isdigit())

    counts = Counter(k for lines in lines_by_page for k in {norm(ln) for ln in lines})
    repeated = {k for k, c in counts.items() if c >= n}
    return [[ln for ln in lines if norm(ln) not in repeated] for lines in lines_by_page]


def read_pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as e:  # pragma: no cover
        raise ExtractionError("PDF를 읽으려면 `pip install -r requirements.txt` 를 먼저 실행하세요.") from e

    try:
        reader = PdfReader(str(path))
        pages = [(p.extract_text() or "") for p in reader.pages]
    except Exception as e:
        raise ExtractionError(f"PDF를 읽지 못했습니다: {e}") from e

    lines_by_page = [[ln.strip() for ln in t.splitlines() if ln.strip()] for t in pages]

    lines_by_page = strip_repeated_lines(lines_by_page)

    text = "\n\n".join("\n".join(lines) for lines in lines_by_page).strip()
    if len(text) < MIN_PDF_CHARS:
        raise ExtractionError(
            "PDF에서 글자를 찾지 못했습니다. 스캔본/이미지 PDF는 지원하지 않습니다 (텍스트가 선택되는 PDF만 가능)."
        )
    return text


def read_docx(path: Path) -> str:
    try:
        import docx
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError as e:  # pragma: no cover
        raise ExtractionError("Word 파일을 읽으려면 `pip install -r requirements.txt` 를 먼저 실행하세요.") from e
    try:
        d = docx.Document(str(path))
        parts: list[str] = []
        for el in d.element.body.iterchildren():  # 본문 순서 그대로 (문단과 표가 섞여 있어도)
            if el.tag.endswith("}p"):
                t = Paragraph(el, d).text.strip()
                if t:
                    parts.append(t)
            elif el.tag.endswith("}tbl"):
                for row in Table(el, d).rows:
                    cells = [c.text.strip().replace("\n", " / ") for c in row.cells]
                    parts.append(" | ".join(cells))
    except Exception as e:
        raise ExtractionError(f"Word 파일을 읽지 못했습니다: {e}") from e
    text = "\n".join(parts).strip()
    if not text:
        raise ExtractionError("Word 파일에서 글자를 찾지 못했습니다.")
    return text


def read_input(path: str | Path) -> str:
    p = Path(path)
    if not p.is_file():
        raise ExtractionError(f"파일을 찾을 수 없습니다: {p}")
    suffix = p.suffix.lower()
    if suffix == ".pdf":
        return read_pdf(p)
    if suffix == ".docx":
        return read_docx(p)
    if suffix in {".txt", ".md", ".json", ""}:
        return p.read_text(encoding="utf-8")
    raise ExtractionError(f"지원하지 않는 파일 형식입니다: {suffix} (txt, md, json, pdf, docx만 가능)")


MAX_PAGE_CHARS = 12_000   # 한 페이지 텍스트 상한
MAX_DESIGN_CHARS = 60_000  # 폴더 전체 상한 (모델 입력 크기 보호)


def read_design_dir(folder: str | Path) -> str:
    """피그마에서 페이지별로 뽑은 txt 폴더를 하나의 문서로 합친다.

    파일 이름 순으로 읽고, 각 파일을 `[디자인 페이지: 파일이름]` 머리 아래에 둔다.
    (파일 이름에 SCR-001 같은 화면 ID나 화면 이름을 넣어 두면 모델이 UI JSON과 짝지을 수 있다.)
    상한을 넘으면 뒤쪽을 자르고 그 사실을 문서 끝에 적는다.
    """
    d = Path(folder)
    if not d.is_dir():
        raise ExtractionError(f"디자인 폴더를 찾을 수 없습니다: {d}")
    files = sorted(f for f in d.iterdir() if f.is_file() and f.suffix.lower() in {".txt", ".md"} and not f.name.startswith("."))
    if not files:
        raise ExtractionError(f"디자인 폴더에 txt/md 파일이 없습니다: {d}")
    parts, total, skipped = [], 0, []
    for f in files:
        text = f.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            continue
        if len(text) > MAX_PAGE_CHARS:
            text = text[:MAX_PAGE_CHARS] + f"\n... (이 페이지는 {MAX_PAGE_CHARS}자에서 잘렸습니다)"
        if total + len(text) > MAX_DESIGN_CHARS:
            skipped.append(f.name)
            continue
        total += len(text)
        parts.append(f"[디자인 페이지: {f.name}]\n{text}")
    if skipped:
        parts.append("[잘린 페이지 — 크기 상한 때문에 포함하지 못함: " + ", ".join(skipped) + "]")
    return "\n\n".join(parts)


def load_screen_plan(ui_doc: str | None = None, design_dir: str | None = None) -> str | None:
    """UI JSON(구조)과 페이지별 디자인 텍스트(문구·배치)를 하나의 화면 계획 문서로 합친다. 둘 다 없으면 None."""
    parts = []
    if ui_doc:
        parts.append(read_input(ui_doc))
    if design_dir:
        parts.append(
            "=== 페이지별 디자인 텍스트 (피그마에서 추출한 원문. 문구와 배치는 이 내용을 우선한다) ===\n"
            + read_design_dir(design_dir)
        )
    return "\n\n".join(parts) if parts else None
