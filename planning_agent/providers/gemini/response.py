# Gemini 응답의 표현 형식만 제한적으로 복구한다. 업무 값 및 공통 검증 계약은 변경하지 않는다.
import json
import re

from pydantic import ValidationError

from core.model_runtime import ModelError
from providers.common.json_response import parse_json_response


_FENCE = re.compile(r'^```(?:json)?[ \t]*\r?\n(.*?)\r?\n```[ \t]*(?=\r?$)',
                    re.MULTILINE | re.DOTALL | re.IGNORECASE)


def _plain_prose(text):
    # 추가 JSON 문서, 배열, 코드 블록이나 잘린 JSON 조각을 설명으로 간주하지 않는다.
    if re.search(r'[{}\[\]`"]', text):
        return False
    decoder = json.JSONDecoder()
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if not any(char.isalpha() for char in line):
            return False
        try:
            _, end = decoder.raw_decode(line)
        except ValueError:
            continue
        if end == len(line) or line[end].isspace():
            return False  # 독립 JSON 값 또는 JSON 값으로 시작하는 모호한 줄
        try:
            decoder.raw_decode(line, end)
        except ValueError:
            continue
        return False  # 공백 없이 이어진 JSON 값도 제외
    return True


def _unwrap(text):
    text = text.strip()
    blocks = list(_FENCE.finditer(text))
    if len(blocks) == 1:
        block = blocks[0]
        before, after = text[:block.start()], text[block.end():]
        if _plain_prose(before) and _plain_prose(after):
            kind = 'fenced_json_with_prose' if before.strip() or after.strip() else 'single_json_fence'
            return block.group(1).strip(), kind
    # JSON 객체가 한 덩어리로 존재하고 설명이 별도 줄에 있는 경우만 복구한다.
    # 첫 { 부터 마지막 } 까지 모두 검증하므로 여러 객체 중 하나를 임의 선택하지 않는다.
    start, end = text.find('{'), text.rfind('}') + 1
    if 0 <= start < end:
        before, after = text[:start], text[end:]
        if ((before or after) and (not before or re.search(r'\n[ \t]*\Z', before))
                and (not after or re.match(r'[ \t]*\r?\n', after))
                and _plain_prose(before) and _plain_prose(after)):
            return text[start:end], 'json_with_prose'
    return text, None


def _resolve(node, root):
    # Pydantic이 생성한 로컬 JSON Schema 참조만 따라간다.
    seen = set()
    while isinstance(node, dict) and '$ref' in node:
        ref = node['$ref']
        if not isinstance(ref, str) or not ref.startswith('#/') or ref in seen:
            return {}
        seen.add(ref)
        # 제약이 추가된 참조/외부 참조 등 판단하기 어려운 계약은 복구하지 않는다.
        if set(node) - {'$ref', 'title', 'description', 'default', 'examples'}:
            return {}
        node = root
        for key in ref[2:].split('/'):
            if not isinstance(node, dict):
                return {}
            node = node.get(key.replace('~1', '/').replace('~0', '~'))
    return node if isinstance(node, dict) else {}


def _same_literal(value, expected):
    return type(value) is type(expected) and value == expected


def _object_matches(value, node, root):
    if not set(node.get('required', ())) <= value.keys():
        return False
    # 컬렉션 이름을 비롯한 실제 스키마의 리터럴 제약만 사용한다. 도메인별 키는 없다.
    for key, field in node.get('properties', {}).items():
        if key not in value:
            continue
        field = _resolve(field, root)
        if 'const' in field and not _same_literal(value[key], field['const']):
            return False
        if 'enum' in field and not any(_same_literal(value[key], x) for x in field['enum']):
            return False
    return True


def _unique_branch(value, branches, root):
    nodes = [_resolve(branch, root) for branch in branches]
    if not all(isinstance(node.get('type'), str) and node['type'] in
               {'object', 'array', 'integer', 'number', 'string', 'boolean', 'null'} for node in nodes):
        return None
    if isinstance(value, str):
        # 문자열을 허용하는 합집합은 원래 의미를 우선한다. 숫자/불리언 혼합도 변환하지 않는다.
        if not all(node['type'] in ('integer', 'null') for node in nodes):
            return None
        candidates = [node for node in nodes if node['type'] == 'integer']
    elif isinstance(value, dict):
        candidates = [node for node in nodes if node['type'] == 'object' and _object_matches(value, node, root)]
    elif isinstance(value, list):
        candidates = [node for node in nodes if node['type'] == 'array']
    else:
        return None
    return candidates[0] if len(candidates) == 1 else None


def _normalize_integers(value, schema, root):
    node = _resolve(schema, root)
    if any(k in node for k in ('allOf', 'if', 'then', 'else', 'not')):
        return value, 0
    if 'anyOf' in node or 'oneOf' in node:
        if 'anyOf' in node and 'oneOf' in node:
            return value, 0
        branch = _unique_branch(value, node.get('anyOf', node.get('oneOf')), root)
        return _normalize_integers(value, branch, root) if branch is not None else (value, 0)
    kind = node.get('type')
    if kind == 'integer' and type(value) is str and re.fullmatch(r'-?(?:0|[1-9][0-9]*)', value):
        try:
            number = int(value)
            if str(number) == value:
                return number, 1
        except ValueError:
            pass
    count = 0
    if kind == 'object' and isinstance(value, dict):
        for key, child in node.get('properties', {}).items():
            if key in value:
                value[key], n = _normalize_integers(value[key], child, root)
                count += n
    elif kind == 'array' and isinstance(value, list) and isinstance(node.get('items'), dict):
        for i, item in enumerate(value):
            value[i], n = _normalize_integers(item, node['items'], root)
            count += n
    return value, count


# Gemini 응답에서 최종 JSON과 실제 사용량을 읽는다.
def parse_gemini_response(text, response_format, *, trace=None):
    text, envelope = _unwrap(text)
    repairs = 0
    try:
        result = parse_json_response(text, response_format, provider='gemini', label='Gemini')
    except ModelError as original:
        # JSON 문법/중복 키/비정상 숫자 오류는 복구 대상이 아니다.
        # 기존 strict 파싱을 통과해 자료형 검증에 도달한 JSON만 검사한다.
        if not isinstance(original.__cause__, ValidationError):
            raise
        if not any(error['type'] == 'int_type' for error in original.__cause__.errors(include_input=False)):
            raise
        # 허용되는 변환은 명확한 정수 필드의 정규 십진 문자열 -> 동일 정수뿐이다.
        schema = response_format.model_json_schema()
        raw, repairs = _normalize_integers(json.loads(text), schema, schema)
        if not repairs:
            raise
        # 전체 원본 계약을 다시 검사한다. 누락 필드, 여분 키, 부울 등은 고치지 않는다.
        try:
            result = parse_json_response(json.dumps(raw, ensure_ascii=False, allow_nan=False),
                                         response_format, provider='gemini', label='Gemini')
        except ModelError:
            raise original from original.__cause__
    if trace:
        if envelope:
            trace('gemini_response_normalized', {'kind': envelope})
        if repairs:
            trace('gemini_response_normalized', {'kind': 'canonical_integer_strings', 'count': repairs})
    return result
