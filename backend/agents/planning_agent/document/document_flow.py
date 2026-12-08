# 요구사항 JSON에서 Word·PDF를 생성하고 파일 해시로 문서의 최신 여부와 승인을 관리한다.

# 요구사항 JSON을 Word/PDF로 만들고, 사용자가 승인했는지 별도의 기록 파일로 관리함

from __future__ import annotations
import json
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from document.planning_word import convert_docx_to_pdf, render_planning_docx
from storage.atomic_io import atomic_bytes as _write_atomic

# 내용 검증에 사용할 파일 내용을 SHA-256 지문으로 바꿈(변경 확인에 사용)
# 전달된 내용의 SHA-256 해시를 계산한다.
def _digest(content: bytes) -> str:
    return sha256(content).hexdigest()

# 요구사항 JSON 이름에서 공통 프로젝트 이름을 뽑아 Word/PDF/승인 기록 경로 세 개를 만듦
# 요구사항 JSON에 대응하는 Word·PDF·승인 기록 경로를 만든다.
def document_paths(requirements_path: Path) -> tuple[Path, Path, Path]:
    name = requirements_path.name
    if not name.endswith('_requirements.json'):
        raise ValueError('요구사항 JSON 파일명은 *_requirements.json 형식이어야 해.')
    stem = requirements_path.with_name(name.removesuffix('_requirements.json') + '_planning')
    return stem.with_suffix('.docx'), stem.with_suffix('.pdf'), stem.with_suffix('.review.json')

# 문서 생성 전체 흐름: JSON 읽기 → Word 생성 → PDF 변환 → 파일 저장 → 승인 대기 기록 작성
# 요구사항 JSON에서 Word와 PDF를 만들고 해시가 포함된 승인 대기 기록을 저장한다.
def generate_document(requirements_path: Path) -> dict:
    if not requirements_path.is_file():
        raise ValueError('먼저 저장된 요구사항 JSON이 필요해.')
    raw = requirements_path.read_bytes()
    from core.rule_catalog import expand_requirements
    data = expand_requirements(json.loads(raw.decode('utf-8-sig')))
    if not isinstance(data, dict) or not data.get('overview'):
        raise ValueError('기획서로 변환할 요구사항 JSON이 올바르지 않아.')
    docx_path, pdf_path, review_path = document_paths(requirements_path)
    docx = render_planning_docx(data)
    pdf = convert_docx_to_pdf(docx)
    if not docx.startswith(b'PK') or not pdf.startswith(b'%PDF-'):
        raise ValueError('생성된 Word 또는 PDF가 올바르지 않아.')
    _write_atomic(docx_path, docx)
    _write_atomic(pdf_path, pdf)
    record = {
        'status': 'pending',
        'requirements_sha256': _digest(raw),
        'docx_sha256': _digest(docx),
        'pdf_sha256': _digest(pdf),
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'approved_at': None,
    }
    _write_atomic(review_path, (json.dumps(record, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    return {'docx': str(docx_path), 'pdf': str(pdf_path), 'status': 'pending'}

# 저장된 승인 기록과 실제 세 파일을 대조해 현재 문서가 유효한지 판단
# 현재 JSON·Word·PDF 해시와 승인 기록을 비교해 문서 상태를 판정한다.
def document_status(requirements_path: Path) -> dict:
    docx_path, pdf_path, review_path = document_paths(requirements_path)
    if not review_path.is_file():
        return {'status': 'missing', 'reason': '생성한 기획서가 없어. /generate-document를 실행해 줘.'}
    try:
        record = json.loads(review_path.read_text(encoding='utf-8'))
        if not isinstance(record, dict) or record.get('status') not in ('pending', 'approved'):
            raise ValueError('승인 기록의 상태가 올바르지 않아.')
        for path, key in ((requirements_path, 'requirements_sha256'),
                          (docx_path, 'docx_sha256'), (pdf_path, 'pdf_sha256')):
            if not path.is_file() or _digest(path.read_bytes()) != record[key]:
                return {'status': 'stale', 'reason': '요구사항 또는 기획서가 변경됐어. /generate-document로 다시 생성해 줘.'}
        return {'status': record['status'], 'docx': str(docx_path), 'pdf': str(pdf_path),
                'approved_at': record.get('approved_at')}
    except (ValueError, KeyError, TypeError):
        return {'status': 'stale', 'reason': '기획서 승인 기록을 읽을 수 없어. /generate-document로 다시 생성해 줘.'}

# 문서를 승인할 때 요구사항과 생성된 Word/PDF가 바뀌지 않았는지 검사
# 현재 요구사항과 실제 문서 해시가 일치할 때만 최종 승인 기록을 저장한다.
def approve_document(requirements_path: Path) -> dict:
    status = document_status(requirements_path)
    if status['status'] not in ('pending', 'approved'):
        raise ValueError(status['reason'])
    if status['status'] == 'approved':
        return status
    _, _, review_path = document_paths(requirements_path)
    record = json.loads(review_path.read_text(encoding='utf-8'))
    record['status'] = 'approved'
    record['approved_at'] = datetime.now(timezone.utc).isoformat()
    _write_atomic(review_path, (json.dumps(record, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    return document_status(requirements_path)
