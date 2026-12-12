# 공식 TXT의 양식과 입력 위치를 검사한다.
from dataclasses import dataclass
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


# 공식 입력 양식의 구조가 올바르지 않을 때 사용하는 오류다.
class TemplateFormatError(ValueError):
    pass


# 공식 입력 양식에서 검증에 사용할 항목 구조를 읽는다.
def _form_spec():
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


# 원문 항목의 이름과 값이 위치한 범위를 담는다.
@dataclass(frozen=True)
class FormField:
    section: str
    block: int
    occurrence: int
    label: str
    line: int
    start: int
    value_start: int
    inline_end: int
    end: int
    followed: bool

    # 항목의 원문 값 전체를 가져온다.
    def raw(self, text: str) -> str:
        return text[self.value_start:self.end]

    # 항목명과 같은 줄에 작성한 값을 가져온다.
    def inline(self, text: str) -> str:
        return text[self.value_start:self.inline_end].strip()

    # 항목명 다음 줄에 이어서 작성한 값을 가져온다.
    def continuation(self, text: str) -> list[str]:
        return [line.strip() for line in text[self.inline_end:self.end].splitlines() if line.strip()]


# 공식 양식의 구역과 항목을 실제 원문 위치와 연결한다.
def scan_template(text: str) -> tuple[FormField, ...]:
    if not isinstance(text, str) or not text.strip() or '\x00' in text:
        raise TemplateFormatError('읽을 수 있는 TXT 내용이 없어요.')
    title, sections = _form_spec()
    headers = list(sections)
    labels = {label for blocks in sections.values() for block in blocks for label in block}
    seen = []
    fields = {}
    current = None
    active = None
    trimmed = text.strip()
    offset = len(text) - len(text.lstrip())
    lines = trimmed.splitlines(keepends=True)
    if lines[0].strip() != title:
        raise TemplateFormatError(f'첫 제목은 "{title}"여야 해요.')
    offset += len(lines[0])
    # 레이블 경계가 나타날 때만 직전 본문을 닫는다. 본문의 들여쓰기와 줄바꿈은 보존한다.
    def close(end, followed):
        nonlocal active
        if active is not None:
            active.extend((end, followed))
            active = None

    for number, raw in enumerate(lines[1:], 2):
        start = offset
        offset += len(raw)
        line = raw.rstrip('\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029')
        stripped = line.strip()
        if not stripped:
            continue
        if not line[0].isspace() and stripped in sections:
            if len(seen) >= len(headers) or stripped != headers[len(seen)]:
                raise TemplateFormatError(f'{number}행: 섹션 순서 또는 중복을 확인해 주세요.')
            close(start, True)
            current = stripped
            seen.append(current)
            fields[current] = []
            continue
        match = _FIELD.fullmatch(line) if not line[0].isspace() else None
        label = match.group(1).strip() if match else None
        if label in labels:
            if current is None:
                raise TemplateFormatError(f'{number}행: 섹션 앞에 필드를 작성할 수 없어요.')
            close(start, True)
            active = [label, number, start, start + match.start(2), start + len(line)]
            fields[current].append(active)
        elif not line[0].isspace() and re.fullmatch(r'\[\d{2}(?:\s+[^\]]+)?\]', stripped):
            raise TemplateFormatError(f'{number}행: 공식 양식에 없는 섹션이에요.')
        elif active is None:
            raise TemplateFormatError(f'{number}행: 필드 이름 뒤에 내용을 작성해 주세요.')
        elif not line[0].isspace() and _UNKNOWN_LABEL.match(line):
            raise TemplateFormatError(f'{number}행: 공식 양식에 없는 필드예요. 본문이라면 들여쓰기해 주세요.')
    close(offset, False)
    if seen != headers:
        raise TemplateFormatError('누락된 섹션: ' + ', '.join(headers[len(seen):]))
    result = []
    for section, blocks in sections.items():
        actual = fields[section]
        index = 0
        for block_index, block in enumerate(blocks):
            occurrence = 0
            while True:
                for label in block:
                    if index == len(actual):
                        raise TemplateFormatError(f'{section}의 "{label}:" 항목이 누락됐어요.')
                    found, number, *positions = actual[index]
                    if found != label:
                        raise TemplateFormatError(f'{number}행: "{label}:" 항목의 순서나 누락·중복을 확인해 주세요.')
                    result.append(FormField(section, block_index, occurrence, found, number, *positions))
                    index += 1
                if block[0] not in _REPEAT_STARTS or index == len(actual) or actual[index][0] != block[0]:
                    break
                occurrence += 1
        if index != len(actual):
            raise TemplateFormatError(f'{actual[index][1]}행: 중복되거나 위치가 잘못된 필드예요.')
    return tuple(result)


# 입력 TXT가 요구하는 양식 구조를 갖췄는지 검증한다.
def validate_template(text: str) -> None:
    scan_template(text)


# 최초 입력 문서가 공식 양식의 등록 조건을 만족하는지 확인한다.
def validate_initial_document(document: DocumentInput) -> None:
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


# 검증을 마친 최초 TXT에서 기능별로 명시된 완료 기준을 읽는다.
def feature_completion_blocks(text: str) -> dict[str, list[str]]:
    try:
        fields = scan_template(text)
    except (ValueError, OSError):
        return {}
    blocks = {}
    feature = None
    for field in fields:
        if field.section != '[03 주요 기능 및 출시 범위]':
            continue
        if field.label == '기능명':
            feature = field.inline(text)
            if not feature or feature in blocks:
                return {}
            blocks[feature] = []
        elif field.label == '완료 기준' and feature is not None:
            criterion = field.inline(text)
            if criterion:
                blocks[feature].append(criterion)
            for value in field.continuation(text):
                bullet = re.fullmatch(r'(?:[-*•]|[0-9]+[.)])\s+(.+)', value)
                if criterion or not bullet:
                    return {}
                blocks[feature].append(bullet[1].strip())
    if any(not values or len(set(values)) != len(values) for values in blocks.values()):
        return {}
    return blocks


# 기능 이름을 대조해 일치하는 공식 양식의 완료 기준을 찾는다.
def match_feature_completion_blocks(text, names):
    blocks = feature_completion_blocks(text)
    names = list(names)
    if len(names) == len(blocks) and set(names) == blocks.keys():
        return blocks
    return {}


# 공식 입력 양식에서 라벨과 같은 줄에 명확히 적힌 항목을 읽는다.
def inline_initial_fields(text: str) -> dict[str, str]:
    selected = {
        '[03 주요 기능 및 출시 범위]': {'제외할 범위', '지원 플랫폼'},
        '[05 기능 정책 및 예외 처리]': {'이용 조건 및 권한', '동작 규칙 및 상태 변화', '추가 고려 사항'},
        '[06 데이터 요소 및 처리 규칙]': {'저장 및 관리 규칙'},
    }
    try:
        fields = scan_template(text)
    except (ValueError, OSError):
        return {}
    return {field.label: field.inline(text) for field in fields
            if field.label in selected.get(field.section, ()) and field.followed
            and not field.continuation(text) and field.inline(text)}


# 양식 제목과 항목 같은 구조 부분의 원문 위치를 찾는다.
def structural_source_refs(text: str, segments: list[str], *, label_only=False) -> set[int]:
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

    # 해당 줄이 공식 양식의 구역이나 항목 경계인지 검사한다.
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


# 양식의 구조 부분을 원문 검토 번호와 연결한다.
def indexed_structural_refs(payload: dict, *, label_only=False) -> set[int]:
    from core.planning_logic import review_segments

    source = payload.get('source_text')
    if not isinstance(source, str):
        return set()
    segments = review_segments(source)
    if payload.get('source_segments') != [{'index': i, 'text': s} for i, s in enumerate(segments)]:
        return set()
    return structural_source_refs(source, segments, label_only=label_only)
