import json
import math
import re
from pydantic import ValidationError
from core.model_runtime import ModelError

# 공급자가 보내온 텍스트에서 JSON 응답을 읽는다.
def parse_json_response(text, response_format, *, provider, label, trace=None):
    # 단일 JSON 코드 펜스만 형식상 제거한다. 앞뒤 설명이나 여러 객체는 복구하지 않는다.
    fenced = re.fullmatch(r'```(?:json)?[ \t]*\r?\n(.*?)\r?\n```', text, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1)
        if trace:
            trace(provider + '_response_normalized', {'kind': 'single_json_fence'})

    # 중복 JSON 키를 거절하고 응답 객체를 만든다.
    def checked(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError('duplicate_json_key:' + key)
            obj[key] = value
        return obj
    # 정상 JSON에서 허용되지 않는 숫자 상수를 거절한다.
    def invalid_constant(_):
        raise ValueError('invalid_json_constant')
    # 유한한 실수 값만 JSON 숫자로 허용한다.
    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError('invalid_json_constant')
        return number
    try:
        # 최초 슬롯의 기존 오류 코드를 보존한다. 다른 작업에서도 중복 키/비정상 숫자를 차단한다.
        raw = json.loads(text, object_pairs_hook=checked, parse_constant=invalid_constant, parse_float=finite_float)
    except (ValueError, json.JSONDecodeError) as exc:
        if str(exc).startswith('duplicate_json_key:'):
            from core.object_contract import InitialSlotDraft
            if issubclass(response_format, InitialSlotDraft):
                raise ModelError('최초 추출 JSON에 중복 키가 있어.', kind='candidate_validation',
                                 issues=[str(exc).replace('duplicate_json_key:', 'duplicate_initial_json_key:', 1)]) from exc
        raise ModelError(f'{label}가 완전하고 유일한 JSON 객체를 반환하지 않았어.', kind='response_schema') from exc
    if not isinstance(raw, dict):
        raise ModelError(f'{label}의 최종 응답이 JSON 객체가 아니야.', kind='response_schema')
    try:
        return response_format.model_validate_json(text, strict=True)
    except ValidationError as exc:
        # 오류 위치와 종류만 제공하고 원문/모델 응답값은 노출하지 않는다.
        issues = ['schema:' + '.'.join(map(str, err['loc'])) + ':' + err['type']
                  for err in exc.errors(include_input=False, include_url=False)[:12]]
        raise ModelError(f'{label} 응답이 기존 작업의 구조화 계약과 일치하지 않아.', kind='response_schema', issues=issues) from exc

