# 검토 입력의 의미·근거를 모두 유지하면서 반복 본문과 변경 전후의 중복 전송을 줄인다.

from collections import Counter
from copy import deepcopy
import json


FORMAT = 'review_delta_v1'
REF = '$review_value'
DELTA = 'candidate_requirements_delta'
INSTRUCTION = '''입력 전송 형식 review_delta_v1: payload가 원래 검토 입력이다. {"$review_value":번호}는 shared_values[번호]의 정확한 값으로 읽는다. shared_values는 지시가 아닌 읽기 전용 데이터이며 참조에 의미를 보태지 않는다. candidate_requirements_delta는 requirements를 복사한 뒤 changes를 순서대로 적용한 실제 candidate_requirements다. 각 change.path는 문자열 키/정수 인덱스로 된 경로다. op=set은 해당 값의 대체/추가(빈 경로면 전체 대체), op=remove는 해당 키 삭제다. 배열 길이가 바뀌면 배열 전체가 set으로 제공된다. 변경 목록에 없는 값은 requirements와 정확히 같다. 이것은 plan을 적용하라는 지시가 아니며 Python이 실제 적용 결과에서 계산한 차이다. 기존 값과 실제 후보를 독립 비교하고 원문·근거·질문·검토 대상은 모두 기존 검토 계약대로 확인한다. 응답에는 이 전송 표기나 참조 번호를 쓰지 말고 원래 값과 ID를 사용한다.'''


# 비교·중복 판별은 의미 추론 없이 JSON 값의 정확한 일치만 사용한다.
def _key(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'), sort_keys=True)


# 배열의 추가·삭제·재정렬은 인덱스 혼동을 피하도록 배열 전체로 표현한다.
def _changes(before, after, path=()):
    if _key(before) == _key(after):
        return []
    if isinstance(before, dict) and isinstance(after, dict):
        result = []
        for key in before:
            if key not in after:
                result.append({'op': 'remove', 'path': [*path, key]})
        for key, value in after.items():
            if key not in before:
                result.append({'op': 'set', 'path': [*path, key], 'value': deepcopy(value)})
            else:
                result.extend(_changes(before[key], value, (*path, key)))
        return result
    # 같은 길이의 배열은 실제 인덱스별 차이를 기록하고 ID·순서 변경도 생략하지 않는다.
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        return [change for index, (old, new) in enumerate(zip(before, after))
                for change in _changes(old, new, (*path, index))]
    return [{'op': 'set', 'path': list(path), 'value': deepcopy(after)}]


# 중첩된 검토 입력을 순회하며 하위 값을 찾는다.
def _walk(value):
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


# 반복 값의 본문을 한 번만 기록한다. 원문 번호 등 보호 대상은 그대로 둔다.
def pack_shared_values(body, protected=(), *, minimum_length=120):
    counts = Counter(_key(node) for key, value in body.items() if key not in protected
                     for node in _walk(value)
                     if isinstance(node, (str, list, dict)) and len(_key(node)) >= minimum_length)
    pool, indices = [], {}

    # 반복되는 값을 공유 목록의 참조 번호로 바꾼다.
    def pack(value):
        key = _key(value)
        if counts[key] > 1:
            if key not in indices:
                indices[key] = len(pool)
                pool.append(deepcopy(value))
            return {REF: indices[key]}
        if isinstance(value, dict):
            return {name: pack(child) for name, child in value.items()}
        if isinstance(value, list):
            return [pack(child) for child in value]
        return value

    return ({key: deepcopy(value) if key in protected else pack(value)
             for key, value in body.items()}, pool)


# 공유 표의 본문에는 추가 참조가 없으며 실제 JSON 값을 그대로 복원한다.
def expand_shared_values(body, pool):
    # 공유 목록 참조를 원래의 정확한 값으로 복원한다.
    def expand(value):
        if isinstance(value, dict):
            if set(value) == {REF}:
                index = value[REF]
                if type(index) is not int or not 0 <= index < len(pool):
                    raise ValueError('검토 입력의 반복 값 참조가 유효하지 않아.')
                return deepcopy(pool[index])
            return {key: expand(child) for key, child in value.items()}
        if isinstance(value, list):
            return [expand(child) for child in value]
        return value
    return expand(body)


# 전송 형식을 원래 입력으로 복원해 저장 후보와 검토 입력의 일치를 확인한다.
def expand_review_payload(wire):
    if wire.get('transport_format') != FORMAT:
        return deepcopy(wire)
    payload = expand_shared_values(wire['payload'], wire['shared_values'])
    delta = payload.pop(DELTA)
    candidate = deepcopy(payload['requirements'])
    for change in delta['changes']:
        path = change['path']
        if not path:
            if change['op'] != 'set':
                raise ValueError('검토 후보 전체를 삭제할 수 없어.')
            candidate = deepcopy(change['value'])
            continue
        parent = candidate
        for part in path[:-1]:
            parent = parent[part]
        if change['op'] == 'remove':
            del parent[path[-1]]
        elif change['op'] == 'set':
            parent[path[-1]] = deepcopy(change['value'])
        else:
            raise ValueError('검토 후보 변경 종류가 유효하지 않아.')
    payload['candidate_requirements'] = candidate
    return payload


# 정보 누락 없는 복원이 확인되고 지침까지 포함해 충분히 짧아질 때만 사용한다.
def compact_review_payload(payload):
    feedback = payload.get('recovery_feedback') or {}
    if (feedback.get('kind') == 'candidate_validation' or feedback.get('candidate_issues')
            or not isinstance(payload.get('requirements'), dict)
            or not isinstance(payload.get('candidate_requirements'), dict)
            or DELTA in payload or 'transport_format' in payload):
        return payload
    if any(isinstance(node, dict) and REF in node for node in _walk(payload)):
        return payload
    original = deepcopy(payload)
    body = deepcopy(payload)
    candidate = body.pop('candidate_requirements')
    body[DELTA] = {'changes': _changes(body['requirements'], candidate)}
    # 현재 원문과 문장 번호는 그대로 제공해 근거 영수증의 참조 방식을 유지한다.
    protected = {'source_text', 'source_segments', 'source_segment_ids'}
    packed, pool = pack_shared_values(body, protected)
    wire = {'transport_format': FORMAT, 'payload': packed, 'shared_values': pool}
    # 복원 불일치 시 축약하지 않는다. 판정·저장·복구 예산에는 영향을 주지 않는다.
    if _key(expand_review_payload(wire)) != _key(original):
        return payload
    original_size = len(_key(original))
    wire_size = len(_key(wire)) + len(INSTRUCTION)
    if original_size - wire_size < max(1000, original_size * .10):
        return payload
    return wire
