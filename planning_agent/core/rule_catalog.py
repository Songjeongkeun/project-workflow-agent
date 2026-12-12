# 동일한 규칙 문장을 참조 형태로 저장하고 기존 JSON 및 문서 표시 형태로 복원한다.

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
import re

FORMAT = 'planning-rule-text/1'
STATE_FORMAT = 'planning-state-rule-text/1'


_SEPARATORS = re.compile(r'(\r\n|\r|\n|(?<=[.!?。！？])[ \t]+(?=\S))')
_ID = re.compile(r'RT-[0-9a-f]{24}')
_NARRATIVE = {
    'behavior_and_value', 'done_criteria', 'eligibility_and_permissions',
    'behavior_and_state_changes', 'condition', 'system_response',
    'user_guidance', 'recovery', 'purpose', 'input_validation',
    'error_and_integrity_handling', 'storage_and_management',
}


# 참조 저장에 사용하는 일관된 JSON 문자열을 만든다.
def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


# 전달된 내용의 SHA-256 해시를 계산한다.
def _digest(value):
    return sha256(_json(value).encode('utf-8')).hexdigest()


# 문자열을 원래 내용이 보존되는 문장 조각으로 나눈다.
def _parts(text):
    return [part for part in _SEPARATORS.split(text) if part]


# 구조화 데이터에서 문자열 말단값의 위치와 내용을 순회한다.
def _text_leaves(value, path=(), eligible=False):
    if isinstance(value, str):
        if eligible:
            yield path, value
    elif isinstance(value, list):
        for i, child in enumerate(value):
            yield from _text_leaves(child, (*path, i), eligible)
    elif isinstance(value, dict):
        for key, child in value.items():
            yield from _text_leaves(child, (*path, key), key in _NARRATIVE)


# 지정한 구조화 경로의 값을 읽는다.
def _get(value, path):
    for key in path:
        value = value[key]
    return value


# 지정한 구조화 경로의 값만 교체한다.
def _set(value, path, replacement):
    parent = _get(value, path[:-1])
    parent[path[-1]] = replacement


# 내용이 완전히 같은 문장 중 저장 공간을 줄일 수 있는 부분만 공통 참조로 바꾼다.
def _encode(value, leaves):
    counts = Counter(part for _, text in leaves for part in _parts(text) if part.strip())
    shared = {}
    for part, count in counts.items():
        rid = 'RT-' + sha256(part.encode('utf-8')).hexdigest()[:24]
        plain = len(_json(part).encode('utf-8'))
        ref = len(_json({'$rule_text': rid}).encode('utf-8'))
        if count > 1 and plain * count > (ref * count + plain + len(rid) + 8):
            if rid in shared and shared[rid] != part:
                raise ValueError('공통 규칙 문장의 식별자가 충돌했어요.')
            shared[rid] = part
    result = deepcopy(value)
    for path, text in leaves:
        chunks = []
        referenced = False
        for part in _parts(text):
            rid = 'RT-' + sha256(part.encode('utf-8')).hexdigest()[:24]
            if shared.get(rid) == part:
                chunks.append('[[' + rid + ']]')
                referenced = True
            else:
                chunks.append(part.replace('[[', '[[[['))
        if referenced:
            _set(result, path, {'$rule_template': ''.join(chunks)})
    return result, dict(sorted(shared.items()))


# 공통 규칙 참조를 정확한 원래 문자열로 복원한다.
def _decode(tree, catalog):
    if not isinstance(catalog, dict):
        raise ValueError('공통 규칙 문장 목록이 올바르지 않아요.')
    for rid, text in catalog.items():
        if (not isinstance(rid, str) or not _ID.fullmatch(rid) or not isinstance(text, str)
                or rid != 'RT-' + sha256(text.encode('utf-8')).hexdigest()[:24]):
            raise ValueError('공통 규칙 문장 또는 식별자가 손상됐어요.')
    used = set()

    # 중첩된 규칙 템플릿 참조를 실제 규칙 내용으로 풀어낸다.
    def walk(value):
        if isinstance(value, list):
            return [walk(v) for v in value]
        if not isinstance(value, dict):
            return value
        if '$rule_template' in value:
            if set(value) != {'$rule_template'} or not isinstance(value['$rule_template'], str):
                raise ValueError('공통 규칙 문장 연결 형식이 올바르지 않아요.')
            template = value['$rule_template']
            parts = []
            cursor = 0
            while cursor < len(template):
                start = template.find('[[', cursor)
                if start == -1:
                    parts.append(template[cursor:])
                    break
                parts.append(template[cursor:start])
                if template.startswith('[[[[', start):
                    parts.append('[[')
                    cursor = start + 4
                    continue
                end = template.find(']]', start+2)
                rid = template[start+2:end] if end != -1 else ''
                if rid not in catalog:
                    raise ValueError('연결된 공통 규칙 문장을 찾지 못했어요.')
                used.add(rid)
                parts.append(catalog[rid])
                cursor = end + 2
            return ''.join(parts)
        if '$rule_text' in value or '$rule_parts' in value:
            raise ValueError('지원하지 않는 공통 규칙 문장 연결 형식이에요.')
        return {k: walk(v) for k, v in value.items()}

    result = walk(tree)
    if used != set(catalog):
        raise ValueError('사용하지 않는 공통 규칙 문장이 포함되어 있어요.')
    return result


# 요구사항의 공통 문장을 별도 규칙 목록과 참조 형태로 묶는다.
def pack_requirements(document):
    tree, catalog = _encode(document, list(_text_leaves(document)))
    return {'format': FORMAT, 'rule_texts': catalog, 'requirements': tree,
            'expanded_sha256': _digest(document)}


# 기존 호환 JSON과 규칙 참조 JSON을 원래 요구사항 구조로 읽는다.
def expand_requirements(data):
    if not isinstance(data, dict):
        raise ValueError('요구사항 JSON 객체가 필요해요.')
    if data.get('format') != FORMAT:
        
        if 'format' in data or 'rule_texts' in data or 'expanded_sha256' in data:
            raise ValueError('지원하지 않는 공통 규칙 JSON 버전이에요.')
        return deepcopy(data)
    if set(data) != {'format', 'rule_texts', 'requirements', 'expanded_sha256'}:
        raise ValueError('공통 규칙 JSON 형식이 올바르지 않아요.')
    result = _decode(data['requirements'], data['rule_texts'])
    if not isinstance(result, dict) or _digest(result) != data['expanded_sha256']:
        raise ValueError('공통 규칙을 연결한 요구사항 내용이 생성 당시와 달라요.')
    
    allowed = {path for path, _ in _text_leaves(result)}
    for path in _reference_paths(data['requirements']):
        if path not in allowed:
            raise ValueError('공통 규칙을 연결할 수 없는 요구사항 항목이에요.')
    return result


# 공통 규칙 참조가 쓰인 실제 경로를 수집한다.
def _reference_paths(value, path=()):
    if isinstance(value, dict):
        if '$rule_template' in value:
            yield path
        else:
            for k, v in value.items():
                yield from _reference_paths(v, (*path, k))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _reference_paths(v, (*path, i))


# 상태 안에서 공통 참조 저장이 가능한 문자열 위치를 순회한다.
def _state_leaves(state):
    cells = state.get('cells', {})
    if not isinstance(cells, dict):
        raise ValueError('프로젝트의 요구사항 저장 칸이 올바르지 않아요.')
    for address, cell in cells.items():
        if not isinstance(address, str) or not isinstance(cell, dict):
            raise ValueError('프로젝트의 요구사항 저장 칸이 올바르지 않아요.')
        if address.split('@', 1)[0].rsplit('.', 1)[-1] not in _NARRATIVE:
            continue
        value = cell.get('value')
        if isinstance(value, str):
            yield ('cells', address, 'value'), value
        elif isinstance(value, list):
            for i, text in enumerate(value):
                if isinstance(text, str):
                    yield ('cells', address, 'value', i), text


# 프로젝트 상태의 동일 문장을 공통 참조 형태로 저장한다.
def pack_state(state):
    tree, catalog = _encode(state, list(_state_leaves(state)))
    
    if not catalog:
        return deepcopy(state)
    return {'format': STATE_FORMAT, 'rule_texts': catalog, 'state': tree,
            'expanded_sha256': _digest(state)}


# 참조 형태로 저장된 프로젝트 상태를 검증 가능한 원래 값으로 복원한다.
def expand_state(data):
    if not isinstance(data, dict):
        raise ValueError('프로젝트 상태 객체가 필요해요.')
    if 'format' not in data:
        return deepcopy(data)
    if data.get('format') != STATE_FORMAT or set(data) != {'format', 'rule_texts', 'state', 'expanded_sha256'}:
        raise ValueError('지원하지 않는 프로젝트 상태 저장 형식이에요.')
    result = _decode(data['state'], data['rule_texts'])
    if not isinstance(result, dict) or _digest(result) != data['expanded_sha256']:
        raise ValueError('프로젝트의 공통 규칙 저장 내용이 손상됐어요.')
    allowed = {path for path, _ in _state_leaves(result)}
    if any(path not in allowed for path in _reference_paths(data['state'])):
        raise ValueError('원문 근거나 시스템 항목에는 공통 규칙 참조를 사용할 수 없어요.')
    return result


# 문장 위치가 속한 기능 범위를 구분해 다른 기능의 규칙으로 합치지 않게 한다.
def _scope(document, path):
    if path[:2] == ('release_scope', 'features'):
        row = document['release_scope']['features'][path[2]]
        return frozenset([row.get('id') or f'feature:{path[2]}'])
    if path[:2] in {('policies', 'exceptions'), ('data_rules', 'fields')}:
        row = _get(document, path[:3])
        return frozenset(row.get('related_features') or [])
    return frozenset()


# 문서 참조 위치에 사용할 섹션·필드 표시 이름을 만든다.
def _label(document, path):
    if path[:2] == ('release_scope', 'features'):
        row = document['release_scope']['features'][path[2]]
        return f"03 / {row.get('name') or row.get('id')} " + ('완료 기준' if path[3] == 'done_criteria' else '동작')
    if path[:2] == ('policies', 'exceptions'):
        return f'05 / 예외 처리 {path[2]+1}'
    labels = {'eligibility_and_permissions': '05 / 이용 조건 및 권한',
              'behavior_and_state_changes': '05 / 동작 규칙 및 상태 변화',
              'storage_and_management': '06 / 저장 및 관리 규칙',
              'input_validation': '06 / 입력·검증 규칙',
              'error_and_integrity_handling': '06 / 오류 및 데이터 무결성 처리'}
    return labels.get(path[-1], '')


# 같은 범위에서 반복된 동일 문장만 문서의 실제 섹션 참조로 바꾼다.
def compact_document_view(document):
    document = expand_requirements(document)
    leaves = list(_text_leaves(document))
    owners = {}

    # 규칙 경로에 따라 문서에서 처리할 우선순위를 정한다.
    def priority(path):
        if 'done_criteria' in path:
            return 0
        if path[:2] == ('policies', 'exceptions'):
            return 1
        if path[-1] in {'storage_and_management', 'input_validation', 'eligibility_and_permissions'}:
            return 2
        if path[-1] == 'behavior_and_value':
            return 3
        return 4

    for path, text in sorted(leaves, key=lambda v: priority(v[0])):
        label = _label(document, path)
        if not label:
            continue
        scope = _scope(document, path)
        for part in _parts(text):
            if part.strip():
                owners.setdefault(part, []).append((path, label, scope))
    result = deepcopy(document)
    for path, text in leaves:
        if path[-1] not in {'behavior_and_value', 'behavior_and_state_changes', 'error_and_integrity_handling'}:
            continue
        scope = _scope(document, path)
        chunks = []
        previous_label = None
        for part in _parts(text):
            candidates = owners.get(part, [])
            owner = next((o for o in candidates if (o[0] == path or
                         (priority(o[0]) < priority(path) and o[2] == scope))), None)
            if (owner and owner[0] != path
                    and len(f'〔{owner[1]} 참조〕') < len(part)):
                label = owner[1]
                if label != previous_label:
                    chunks.append(f'〔{label} 참조〕')
                previous_label = label
            else:
                chunks.append(part)
                if part.strip():
                    previous_label = None
        _set(result, path, ''.join(chunks))
    return result
