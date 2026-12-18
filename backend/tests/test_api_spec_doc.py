"""API 명세서 Word·PDF (A03 기술 명세로 만든다)."""

from io import BytesIO

import pytest
from docx import Document

from agents import api_spec_doc

SPEC = {
    "components": [{"name": "도서 API", "role": "대여·반납 처리", "feature_ids": ["FEAT-001"]}],
    "apis": [{
        "method": "POST", "path": "/api/books/{book_id}/borrow", "purpose": "도서 대여", "request": "본문 없음",
        "response": "201 대여 기록", "feature_ids": ["FEAT-001"], "linked_ac_ids": ["AC-001-01"],
        "errors": [{"condition": "이미 대여 중", "status": 409, "message": "이미 대여 중인 책입니다"}],
    }],
    "data_entities": [{"name": "Loan(대여 기록)", "fields": [{"name": "book_id", "data_type": "integer", "is_required": True, "rule": None}],
                       "constraints": ["반납하지 않은 대여 기록은 한 책에 하나"], "feature_ids": ["FEAT-001"]}],
}


def _texts(docx: bytes) -> str:
    doc = Document(BytesIO(docx))
    cells = [c.text for t in doc.tables for row in t.rows for c in row.cells]
    return "\n".join([p.text for p in doc.paragraphs] + cells)


def test_docx_has_api_list_details_data_and_components():
    text = _texts(api_spec_doc.render_docx(SPEC))
    for expected in ("API 명세서", "1. API 목록", "POST /api/books/{book_id}/borrow", "도서 대여", "FEAT-001, AC-001-01",
                     "본문 없음", "201 대여 기록", "409", "이미 대여 중인 책입니다",
                     "Loan(대여 기록)", "book_id", "integer", "반납하지 않은 대여 기록은 한 책에 하나", "대여·반납 처리"):
        assert expected in text, expected


def test_empty_spec_still_makes_a_document():
    assert "(없음)" in _texts(api_spec_doc.render_docx({}))


def test_control_characters_do_not_break_word():
    spec = {"apis": [{"method": "GET", "path": "/x", "purpose": "목적\x00\x0b끝"}]}
    assert "목적끝" in _texts(api_spec_doc.render_docx(spec))


def test_pdf_with_libreoffice():
    """LibreOffice가 있는 곳(서버·개발 PC)에서만 실제로 PDF를 만들어 본다."""
    from agents.planning_agent.document.planning_word import PlanningDocumentError

    try:
        pdf = api_spec_doc.render_pdf(SPEC)
    except PlanningDocumentError as e:
        if "설치" in str(e):
            pytest.skip("LibreOffice가 없다")
        raise
    assert pdf.startswith(b"%PDF-")


def test_revisions_section():
    spec = {**SPEC, "revisions": [{"at": "2026-12-10 15:00", "requests": ["G4 반려: 409 메시지를 바꿔 주세요"],
                                   "changed_files": ["app/loans.py"], "summary": "메시지 수정"}]}
    text = _texts(api_spec_doc.render_docx(spec))
    for expected in ("5. 반려 뒤 수정 내역", "수정 1 (2026-12-10 15:00)", "G4 반려: 409 메시지를 바꿔 주세요", "app/loans.py", "메시지 수정"):
        assert expected in text, expected
    assert "반려 뒤 수정 내역" not in _texts(api_spec_doc.render_docx(SPEC))


def test_written_time_is_korean_time(monkeypatch):
    """서버 시간대가 UTC여도 명세서에 적는 시각은 한국 시간이다 (UTC 20:23 → 다음 날 05:23)."""
    from datetime import datetime, timezone

    utc = datetime(2026, 12, 14, 20, 23, tzinfo=timezone.utc)

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return utc.astimezone(tz) if tz else utc.replace(tzinfo=None)

    monkeypatch.setattr(api_spec_doc, "datetime", Fixed)
    assert "(2026-12-15 05:23)" in _texts(api_spec_doc.render_docx(SPEC))
