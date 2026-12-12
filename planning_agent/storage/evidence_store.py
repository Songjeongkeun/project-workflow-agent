# 원문 인용에 안정적인 근거 ID를 부여하고 변경·검토에 사용된 근거의 실제 위치를 확인한다.

import json
from hashlib import sha256


# 원문 근거 내용에서 안정적인 식별자를 만든다.
def evidence_id(ref):
    identity = json.dumps(ref.model_dump(), sort_keys=True, ensure_ascii=False)
    return 'EV-' + sha256(identity.encode()).hexdigest()[:24]


# 저장된 근거를 식별자로 찾을 수 있는 목록을 만든다.
def evidence_index(state):
    from core.planning_schema import state_evidence
    result = {}
    for ref in state_evidence(state):
        key = evidence_id(ref)
        if key in result and result[key] != ref:
            raise ValueError('근거 참조 충돌')
        result[key] = ref
    return result


# 모델에는 안정적인 근거 참조와 인용만 보내고 전체 출처 정보는 Python에 보존한다.
def evidence_catalog(state):
    return {key: {'quote': ref.quote} for key, ref in evidence_index(state).items()}


# 모델이 지정한 근거 참조를 실제 저장된 원문 근거와 연결한다.
def bind_evidence(operation, state):
    references = operation.evidence_refs
    index = evidence_index(state) if references else {}
    if len(references) != len(set(references)) or any(key not in index for key in references):
        raise ValueError('기존 근거 참조가 없거나 중복됐어')
    operation._prior_evidence = [index[key].model_copy(deep=True) for key in references]
    return operation


# 변경 작업에 쓰인 직접 인용과 기존 근거를 수집한다.
def operation_evidence(operation, source, start, end):
    from core.planning_logic import source_evidence
    current = source_evidence(source, start, end, operation.quotes)
    if not current:
        raise ValueError('현재 입력의 근거가 필요해')
    return current + [ref for ref in operation._prior_evidence if ref not in current]


# 상태를 바꾸기 전에 인용과 과거 근거 참조가 실제로 유효한지 검사한다.
def turn_operation_grounding(operations, before, source, start, end):
    if not operations:
        return [], []
    index = evidence_index(before)
    from core.planning_logic import source_evidence, Rejected
    records, issues = [], []
    for i, op in enumerate(operations):
        prefix = f'operation[{i}]'
        current = []
        try:
            current = source_evidence(source, start, end, op.quotes)
            if not current:
                issues.append(prefix + ':current_evidence_required')
        except (Rejected, ValueError):
            issues.append(prefix + ':invalid_current_quote')
        unknown = [key for key in op.evidence_refs if key not in index]
        if unknown:
            issues.append(prefix + ':unknown_prior_evidence:' + ','.join(unknown))
        records.append({'operation_index': i,
                        'current': [review_evidence(ref) for ref in current],
                        'historical_context': [review_evidence(index[key]) for key in op.evidence_refs if key in index]})
    return records, issues


# 독립 검토에 필요한 실제 원문 근거를 구성한다.
def review_evidence(ref):
    return {'id': evidence_id(ref), 'quote': ref.quote, 'source': ref.source,
            'digest': ref.digest, 'start': ref.start, 'end': ref.end}


# 원문 근거의 출처, 해시, 위치 및 현재 입력 구간을 정확히 대조한다.
def current_source_evidence(ref, source, start, end):
    return (ref.digest == source.digest and ref.source == (source.name or '자연어 입력')
            and start <= ref.start < ref.end <= end
            and source.text[ref.start:ref.end] == ref.quote)


# 삭제된 값도 포함해 변경 전후 실제로 검증된 근거를 검토에 제공한다.
def turn_candidate_evidence(before, after, targets, source):
    changes = {}
    for change in after.changes[len(before.changes):]:
        changes.setdefault(change.target.key(), []).extend(change.evidence)
    # 같은 근거 ID의 중복을 제거해 검토용 인용 목록을 구성한다.
    def pack(refs):
        return [review_evidence(ref) for ref in dict((evidence_id(r),r) for r in refs).values()]
    # 근거의 원문 해시·출처·위치·인용이 이번 입력과 정확히 일치하는지 검사한다.
    def is_current(ref):
        return current_source_evidence(ref, source, 0, len(source.text))
    result = {}
    for key in sorted(targets):
        old, new = before.cells.get(key), after.cells.get(key)
        refs = (new.evidence if new else [])
        result[key] = {
            'before_value': old.value if old else None,
            'after_value': new.value if new else None,
            'before_evidence': pack(old.evidence if old else []),
            'after_current_evidence': pack([ref for ref in refs if is_current(ref)]),
            'after_historical_evidence': pack([ref for ref in refs if not is_current(ref)]),
            'change_evidence': pack(changes.get(key, [])),
        }
    return result
