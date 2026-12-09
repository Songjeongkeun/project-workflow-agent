"""최초 TXT의 파일 및 양식만 검사한다. 요구사항 추출은 기존 Agent가 담당한다."""
from pathlib import Path
import re

from storage.file_reader import DocumentInput, decode_text

TEMPLATE_FILENAME = 'planning_initial_input.txt'
TEMPLATE_VERSION = '1.0'
_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / 'templates' / TEMPLATE_FILENAME
# 공식 양식의 빈 줄로 구분된 블록 중 반복을 허용할 항목의 첫 레이블.
_REPEAT_STARTS = frozenset({'지표', '기능명', '기술 영역', '화면', '발생 상황', '데이터 항목', '단계', '용어'})
_FIELD = re.compile(r'^([^:：\[\]\r\n]+?)\s*[:：](.*)$')
_UNKNOWN_LABEL = re.compile(r'^[가-힣][가-힣 \t·/()0-9_-]{0,32}\s*[:：](?:[ \t]+|$)')


class TemplateFormatError(ValueError):
    """사용자가 수정할 수 있는 최초 양식 오류."""


def _form_spec():
    """공식 TXT 자체에서 제목, 섹션 및 필드 순서를 읽는다. 값/JSON 매핑은 하지 않는다."""
    title, *lines = _TEMPLATE_PATH.read_text(encoding='utf-8-sig').strip().splitlines()
    sections = {}
    blocks = None
    block = None
    for line in lines:
        line = line.strip()
        if not line:
            block = None
        elif line.startswith('[') and line.endswith(']'):
            if line in sections:
                raise ValueError('공식 TXT 양식에 중복 섹션이 있어요.')
            blocks = sections[line] = []
            block = None
        elif (match := _FIELD.fullmatch(line)) is not None:
            if blocks is None:
                raise ValueError('공식 TXT 양식에 섹션이 없어요.')
            if block is None:
                block = []
                blocks.append(block)
            block.append(match.group(1).strip())
    if not sections or any(not blocks for blocks in sections.values()):
        raise ValueError('공식 TXT 양식의 섹션 또는 필드가 비어 있어요.')
    return title, sections


def validate_template(text: str) -> None:
    """제목, 섹션, 레이블 순서와 반복 블록만 검사. 입력값의 의미는 검사하지 않는다."""
    if not isinstance(text, str) or not text.strip() or '\x00' in text:
        raise TemplateFormatError('읽을 수 있는 TXT 내용이 없어요.')
    title, sections = _form_spec()
    headers = list(sections)
    labels = {label for blocks in sections.values() for block in blocks for label in block}
    seen = []
    fields = {}
    current = None
    active = False
    lines = text.strip().splitlines()
    if lines[0].strip() != title:
        raise TemplateFormatError(f'첫 제목은 "{title}"여야 해요.')
    for number, line in enumerate(lines[1:], 2):
        stripped = line.strip()
        if not stripped:
            continue
        if not line[0].isspace() and stripped in sections:
            if len(seen) >= len(headers) or stripped != headers[len(seen)]:
                raise TemplateFormatError(f'{number}행: 섹션 순서 또는 중복을 확인해 주세요.')
            current = stripped
            seen.append(current)
            fields[current] = []
            active = False
            continue
        match = _FIELD.fullmatch(line) if not line[0].isspace() else None
        label = match.group(1).strip() if match else None
        if label in labels:
            if current is None:
                raise TemplateFormatError(f'{number}행: 섹션 앞에 필드를 작성할 수 없어요.')
            fields[current].append((label, number))
            active = True
        elif not line[0].isspace() and re.fullmatch(r'\[\d{2}(?:\s+[^\]]+)?\]', stripped):
            raise TemplateFormatError(f'{number}행: 공식 양식에 없는 섹션이에요.')
        elif not active:
            raise TemplateFormatError(f'{number}행: 필드 이름 뒤에 내용을 작성해 주세요.')
        elif not line[0].isspace() and _UNKNOWN_LABEL.match(line):
            raise TemplateFormatError(f'{number}행: 공식 양식에 없는 필드예요. 본문이라면 들여쓰기해 주세요.')
    if seen != headers:
        raise TemplateFormatError('누락된 섹션: ' + ', '.join(headers[len(seen):]))
    for section, blocks in sections.items():
        actual = fields[section]
        index = 0
        for block in blocks:
            while True:
                for label in block:
                    if index == len(actual):
                        raise TemplateFormatError(f'{section}의 "{label}:" 항목이 누락됐어요.')
                    found, number = actual[index]
                    if found != label:
                        raise TemplateFormatError(f'{number}행: "{label}:" 항목의 순서나 누락·중복을 확인해 주세요.')
                    index += 1
                if block[0] not in _REPEAT_STARTS or index == len(actual) or actual[index][0] != block[0]:
                    break
        if index != len(actual):
            raise TemplateFormatError(f'{actual[index][1]}행: 중복되거나 위치가 잘못된 필드예요.')


def validate_initial_document(document: DocumentInput) -> None:
    """실제 TXT와 원문 좌표를 검증하고 공식 양식 여부만 판단한다."""
    if not isinstance(document, DocumentInput):
        raise TemplateFormatError('최초 요구사항은 실제 TXT 파일로 등록해 주세요.')
    if not document.name or Path(document.name).suffix.lower() != '.txt':
        raise TemplateFormatError('최초 요구사항 파일은 TXT 형식이어야 해요.')
    if not isinstance(document.raw, bytes) or not document.raw or len(document.raw) > 25 * 1024 * 1024:
        raise TemplateFormatError('비어 있지 않은 25MB 이하 TXT 파일을 등록해 주세요.')
    original = decode_text(document.raw)
    if ('\x00' in original or original.strip() != document.text
            or document.evidence_offset != len(original) - len(original.lstrip())):
        raise TemplateFormatError('TXT 원본과 분석용 텍스트 또는 원문 위치가 일치하지 않아요.')
    validate_template(document.text)


def feature_completion_blocks(text: str) -> dict[str, list[str]]:
    """Read unambiguous literal criteria from a validated whole official form."""
    try:
        validate_template(text)
        _, sections = _form_spec()
    except (ValueError, OSError):
        return {}
    labels = {label for blocks in sections.values() for block in blocks for label in block}
    blocks = {}
    feature = None
    in_criteria = False
    inline = False
    for line in text.strip().splitlines()[1:]:
        value = line.strip()
        if not value:
            continue
        if not line[0].isspace() and value in sections:
            feature = None
            in_criteria = False
            continue
        field = _FIELD.fullmatch(line) if not line[0].isspace() else None
        label = field[1].strip() if field else None
        if label in labels:
            in_criteria = label == '완료 기준' and feature is not None
            if label == '기능명':
                feature = field[2].strip()
                if not feature or feature in blocks:
                    return {}
                blocks[feature] = []
            elif in_criteria:
                criterion = field[2].strip()
                inline = bool(criterion)
                if inline:
                    blocks[feature].append(criterion)
            continue
        if in_criteria:
            bullet = re.fullmatch(r'(?:[-*•]|[0-9]+[.)])\s+(.+)', value)
            if inline or not bullet:
                return {}
            blocks[feature].append(bullet[1].strip())
    if any(not values or len(set(values)) != len(values) for values in blocks.values()):
        return {}
    return blocks


def match_feature_completion_blocks(text, names):
    blocks = feature_completion_blocks(text)
    names = list(names)
    if len(names) == len(blocks) and set(names) == blocks.keys():
        return blocks
    return {}


def inline_initial_fields(text: str) -> dict[str, str]:
    """Read unambiguous inline values from the official form."""
    selected = {
        '[03 주요 기능 및 출시 범위]': {'제외할 범위', '지원 플랫폼'},
        '[05 기능 정책 및 예외 처리]': {'이용 조건 및 권한', '동작 규칙 및 상태 변화', '추가 고려 사항'},
        '[06 데이터 요소 및 처리 규칙]': {'저장 및 관리 규칙'},
    }
    try:
        validate_template(text)
        _, sections = _form_spec()
    except (ValueError, OSError):
        return {}
    labels = {label for blocks in sections.values() for block in blocks for label in block}
    lines = [line for line in text.splitlines() if line.strip()]
    section = None
    result = {}
    for line, following in zip(lines, lines[1:]):
        if not line[0].isspace() and line.strip() in sections:
            section = line.strip()
        if section not in selected or line[0].isspace():
            continue
        match = _FIELD.fullmatch(line)
        if not match or match[1].strip() not in selected[section] or following[0].isspace():
            continue
        next_field = _FIELD.fullmatch(following)
        if following.strip() in sections or (next_field and next_field[1].strip() in labels):
            value = match[2].strip()
            if value:
                result[match[1].strip()] = value
    return result


def structural_source_refs(text: str, segments: list[str], *, label_only=False) -> set[int]:
    """검증된 전체 양식에서 값이 없는 구조 표기만 찾는다. 원문/번호/값은 변경하지 않는다."""
    from core.planning_logic import review_segments

    try:
        title, sections = _form_spec()
        if not text.strip() or text.strip().splitlines()[0].strip() != title:
            return set()
        validate_template(text)
    except (ValueError, OSError):
        # 선택적 최적화이므로 양식을 확실히 검증할 수 없으면 기존 검토를 사용한다.
        return set()
    labels = {label for blocks in sections.values() for block in blocks for label in block}
    lines = text.strip().splitlines()
    # 줄 단위 번호와 기존 의미 검토 번호가 완전히 일치하는 경우에만 사용한다.
    by_line = [review_segments(line) for line in lines]
    if [part for parts in by_line for part in parts] != segments:
        return set()

    def boundary(line):
        if not line or line[0].isspace():
            return False
        match = _FIELD.fullmatch(line)
        return line.strip() in sections or bool(match and match.group(1).strip() in labels)

    # 뒤의 첫 비공백 줄이 다음 필드/섹션인 경우에만 공란임이 확실하다.
    next_content = None
    empty = set()
    for i in range(len(lines)-1, -1, -1):
        line = lines[i]
        if not line.strip():
            continue
        match = _FIELD.fullmatch(line) if not line[0].isspace() else None
        if (match and match.group(1).strip() in labels and not match.group(2).strip()
                and (next_content is None or boundary(next_content))):
            empty.add(i)
        next_content = line
    if label_only:
        # 라벨 자체에는 값이 없다. 이어지는 본문 번호는 절대 포함하지 않는다.
        empty = {i for i, line in enumerate(lines) if line and not line[0].isspace()
                 and (m := _FIELD.fullmatch(line)) and m.group(1).strip() in labels
                 and not m.group(2).strip()}
    result = set()
    offset = 0
    for i, (line, parts) in enumerate(zip(lines, by_line)):
        if len(parts) == 1 and ((i == 0 and line.strip() == title)
                or (not line[0].isspace() and line.strip() in sections) or i in empty):
            result.add(offset)
        offset += len(parts)
    return result


def indexed_structural_refs(payload: dict, *, label_only=False) -> set[int]:
    """검토 입력의 원문 번호와 실제 전체 양식이 일치하는 경우에만 구조 번호를 반환한다."""
    from core.planning_logic import review_segments

    source = payload.get('source_text')
    if not isinstance(source, str):
        return set()
    segments = review_segments(source)
    if payload.get('source_segments') != [{'index': i, 'text': s} for i, s in enumerate(segments)]:
        return set()
    return structural_source_refs(source, segments, label_only=label_only)
