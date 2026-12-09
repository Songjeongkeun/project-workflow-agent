"""Gemini JSON Schema 전송 계약. 공통 Pydantic 계약은 수정하지 않는다.

자동 모드는 공식 지원 부분집합을 보수적으로 사용한다. 알 수 없는 제약,
재귀 또는 복잡한 계약은 기존 프롬프트 계약으로 처리한다. 이 기준은
서비스의 공식 한도가 아니라 로컬 호환성 가드다.
"""
from dataclasses import dataclass
import json

from providers.common.transport import compact_schema

# 공급자 구조화 응답 스키마의 형식은 Gemini API 문서를 참고한다. https://ai.google.dev/api/generate-content
_SUPPORTED = frozenset({'$defs', '$ref', 'type', 'format', 'description', 'enum',
    'items', 'prefixItems', 'minItems', 'maxItems', 'minimum', 'maximum', 'anyOf',
    'properties', 'additionalProperties', 'required', 'propertyOrdering'})
MAX_SCHEMA_BYTES = 32768
MAX_EXPANDED_NODES = 2500
MAX_SCHEMA_DEPTH = 18
MAX_UNION_BRANCHES = 16


# Gemini 지침에 넣을 스키마를 JSON으로 변환한다.
def schema_json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


class _Unsupported(ValueError):
    pass


@dataclass(frozen=True)
class SchemaPlan:
    original: dict
    native: dict | None
    reason: str

    # 선택된 Gemini 전송 모드를 반환한다.
    @property
    def mode(self):
        return 'native_json_schema' if self.native is not None else 'schema_guided_json'


def _convert(node):
    if isinstance(node, bool):
        return node
    if not isinstance(node, dict):
        raise _Unsupported('invalid_schema_node')
    result = {}
    for key, value in node.items():
        if key in ('title', 'default'):
            # 기본값은 검증 제약이 아니다. 원래 Pydantic 파서가 적용한다.
            # 필드명 title/default는 properties 아래에서 별도로 보존한다.
            continue
        if key == 'const':
            if type(value) not in (str, int, float) or 'enum' in node:
                raise _Unsupported('unsupported_const')
            result['enum'] = [value]
            continue
        if key not in _SUPPORTED:
            # pattern, discriminator, oneOf(서버에서는 anyOf), allOf 등의
            # 제약을 약화하거나 제거하지 않고 전체 기존 계약으로 전환한다.
            raise _Unsupported('unsupported_keyword')
        if key in ('properties', '$defs'):
            if not isinstance(value, dict):
                raise _Unsupported('invalid_schema_mapping')
            result[key] = {name: _convert(child) for name, child in value.items()}
        elif key in ('anyOf', 'prefixItems'):
            if not isinstance(value, list) or not value or len(value) > MAX_UNION_BRANCHES:
                raise _Unsupported('complex_schema_branches')
            result[key] = [_convert(child) for child in value]
        elif key in ('items', 'additionalProperties'):
            result[key] = _convert(value)
        elif key == 'enum':
            if not isinstance(value, list) or not value or any(type(v) not in (str, int, float) for v in value):
                raise _Unsupported('unsupported_enum')
            result[key] = value
        else:
            result[key] = value
    if '$ref' in result and set(result) != {'$ref'}:
        # $ref 옆 설명은 최초 고정 슬롯에도 존재한다. 설명을 제거하지 않고
        # 단일 anyOf로 감싸면 참조의 검증 의미는 동일하고 서버 제약도 지킨다.
        if set(result) == {'$ref', 'description'}:
            result = {'anyOf': [{'$ref': result['$ref']}], 'description': result['description']}
        else:
            raise _Unsupported('reference_siblings')
    return result


def _shorten_definitions(root):
    # 정의 이름은 내부 참조 주소다. 실제 properties/enum/설명/값은 유지한다.
    definitions = root.get('$defs', {})
    def pointer(name):
        return '#/$defs/' + name.replace('~', '~0').replace('/', '~1')
    names = {name: 'd' + str(i) for i, name in enumerate(sorted(definitions))}
    refs = {pointer(name): pointer(alias) for name, alias in names.items()}
    def visit(node, *, is_root=False):
        if isinstance(node, bool):
            return node
        result = {}
        for key, value in node.items():
            if key == '$defs':
                if not is_root:
                    raise _Unsupported('nested_definitions')
                result[key] = {names[name]: visit(child) for name, child in value.items()}
            elif key == '$ref':
                if not isinstance(value, str) or value not in refs:
                    raise _Unsupported('unsupported_reference')
                result[key] = refs[value]
            elif key == 'properties':
                result[key] = {name:visit(child) for name,child in value.items()}
            elif key in ('anyOf', 'prefixItems'):
                result[key] = [visit(child) for child in value]
            elif key in ('items', 'additionalProperties'):
                result[key] = visit(value)
            else:
                result[key] = value
        return result
    shortened = visit(root, is_root=True)
    return shortened if len(schema_json(shortened)) < len(schema_json(root)) else root


def _check_graph(root):
    nodes = 0
    def walk(node, depth, ancestors):
        nonlocal nodes
        nodes += 1
        if nodes > MAX_EXPANDED_NODES or depth > MAX_SCHEMA_DEPTH:
            raise _Unsupported('complex_schema_graph')
        if isinstance(node, bool):
            return
        if not isinstance(node, dict):
            raise _Unsupported('invalid_schema_node')
        if depth > 0 and '$defs' in node:
            raise _Unsupported('nested_definitions')
        if '$ref' in node:
            ref = node['$ref']
            if not isinstance(ref, str) or not ref.startswith('#/$defs/') or ref in ancestors:
                raise _Unsupported('unsupported_reference')
            target = root
            for part in ref[2:].split('/'):
                part = part.replace('~1', '/').replace('~0', '~')
                if not isinstance(target, dict) or part not in target:
                    raise _Unsupported('unresolved_reference')
                target = target[part]
            walk(target, depth + 1, ancestors | {ref})
            return
        for child in node.get('properties', {}).values():
            walk(child, depth + 1, ancestors)
        for name in ('anyOf', 'prefixItems'):
            for child in node.get(name, []):
                walk(child, depth + 1, ancestors)
        for name in ('items', 'additionalProperties'):
            if name in node:
                walk(node[name], depth + 1, ancestors)
    walk(root, 0, frozenset())
    # 참조되지 않은 정의도 서버가 검사할 수 있으므로 별도로 검사한다.
    for name, node in root.get('$defs', {}).items():
        walk(node, 1, frozenset({'#/$defs/' + name.replace('~','~0').replace('/','~1')}))


# Gemini가 지원하는 스키마 제약과 안내 형식을 선택한다.
def prepare_schema(schema, mode):
    original = compact_schema(schema)
    if mode == 'guided':
        return SchemaPlan(original, None, 'configured_guided')
    try:
        native = _convert(original)
        if not isinstance(native, dict) or native.get('type') != 'object':
            raise _Unsupported('non_object_root')
        native = _shorten_definitions(native)
        if len(schema_json(native).encode('utf-8')) > MAX_SCHEMA_BYTES:
            raise _Unsupported('complex_schema_size')
        _check_graph(native)
    except _Unsupported as exc:
        return SchemaPlan(original, None, str(exc))
    return SchemaPlan(original, native, 'supported_subset')
