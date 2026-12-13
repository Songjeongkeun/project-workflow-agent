# 공식 양식의 정책이 원문 근거와 함께 반영됐는지 검사한다.
from __future__ import annotations

from core.planning_logic import locate, review_segments
from extraction.semantic_references import literal, read_cells, candidate_aliases, source_line_segments
from storage.template_validator import validate_template, _form_spec, _FIELD

# 공식 양식에서 업무 종류에 상관없이 사용하는 자유 서술 정책 항목이다.
# 원문의 항목 위치가 의미상 저장 위치를 강제하지 않는다.
_POLICY_SLOTS = {
    '[05 기능 정책 및 예외 처리]': frozenset({
        '이용 조건 및 권한', '동작 규칙 및 상태 변화', '추가 고려 사항'}),
    '[06 데이터 요소 및 처리 규칙]': frozenset({
        '저장 및 관리 규칙', '입력·검증 규칙', '오류 및 데이터 무결성 처리'}),
}

POLICY_COVERAGE_GUIDANCE = (
    'policy_source_refs는 검증된 최초 양식의 정책·데이터 처리 규칙 본문 번호다. '
    '한 번호의 독립적인 주체·동작·조건·결과·금지·수치·예외를 각각 확인한다. '
    'represented는 실제 저장값의 해당 의미를 확인한 뒤 그 사실을 뒷받침하는 '
    '원문 근거가 연결된 실제 읽기 위치 또는 원문과 현재 값 양쪽에 존재하는 정확한 사실 구절을 선택한다. '
    '관련 분야의 비어 있지 않은 필드, 동일 용어, 원문 인용 자체는 전체 의미의 증명이 아니다. '
    'coverage_unanchored_policy_fact 오류는 읽기 근거 재확인 요청이지 누락 확정이나 교정 권한이 아니다. '
    '재검토 시 해당 원문 번호의 모든 독립 사실을 다시 확인한다. 실제 보존 위치가 다른 필드에 있다면 그 위치를 선택하고, '
    '실제 누락이면 해당 누락 사실과 기존 계약에 맞는 정확한 교정 대상을 반환한다. '
    '근거 부족을 피하려고 존재하는 정책을 not_requirement/undecided로 바꾸거나 원문에 없는 교정을 만들지 않는다.'
)
POLICY_ACCURACY_GUIDANCE = (
    'policy_source_refs의 원문을 coverage_ledger의 판정과 독립적으로 다시 확인한다. '
    'represented 판정이나 source_refs는 의미 승인 증거가 아니다. 해당 번호의 모든 독립 사실을 '
    'candidate_json과 실제 읽기 위치의 값에 대조한다. 한 조건만 보존된 복합 문장, '
    '일부 범위의 규칙을 전체 규칙으로 오판한 경우, 다른 목적으로 사용된 동일 용어를 구분한다. '
    'coverage가 정상으로 잘못 판정하거나 사실 자체를 누락했다면 새 실제 missing issue와 정확한 targets를 기존 issues에 반환한다. '
    '이미 전달된 missing_issues는 기존 missing_checks로만 검토하고 중복 지적하지 않는다. '
    '기존 필드 영수증과 교정 전후의 정상 값·원문 근거 보존 검증은 그대로 수행한다.'
)


# 공식 양식 정책의 실제 문장과 원문 번호를 연결한다.
def policy_source_units(window, segments):
    try:
        validate_template(window)
        _, sections = _form_spec()
    except (ValueError, OSError):
        return {}
    line_segments = source_line_segments(window, segments)
    if line_segments is None:
        return {}
    active = False
    section = None
    result = {}
    offset = 0
    for line, parts in line_segments:
        text = line.strip()
        if text and not line[0].isspace() and text in sections:
            section, active = text, False
        else:
            match = _FIELD.fullmatch(line) if line and not line[0].isspace() else None
            labels = {label for block in sections.get(section, []) for label in block}
            label = match[1].strip() if match else None
            if label in labels:
                active = label in _POLICY_SLOTS.get(section, ())
                if active and parts:
                    first = _FIELD.fullmatch(parts[0])
                    if first and first[1].strip() == label and first[2].strip():
                        result[offset] = first[2].strip()
                    result.update((offset + n, part) for n, part in enumerate(parts[1:], 1))
            elif active:
                result.update((offset + n, part) for n, part in enumerate(parts))
        offset += len(parts)
    return result


# 검토할 값에서 문자열 내용을 꺼낸다.
def _texts(cell):
    values = cell.value if isinstance(cell.value, list) else [cell.value]
    return [value for value in values if isinstance(value, str) and value.strip()]


# 원문 정책 문장이 값이나 근거에 정확하게 존재하는지 확인한다.
def _contains_statement(text, statement):
    # 유사도 대신 정확한 값·문장 또는 실제 원문 인용으로 확인한다.
    # 기존 locate 함수는 숫자의 경계도 확인한다.
    normalized = literal(statement)
    return bool(normalized and (literal(text) == normalized
                or any(literal(part) == normalized for part in review_segments(text))
                or (statement.endswith(('.', '!', '?', '。', '！', '？'))
                    and locate(text, statement) is not None)))


# 정책이 반영됐다는 판정에 실제 저장값 또는 원문 근거가 있는지 확인한다.
def policy_fact_anchored(fact, source, body, cells):
    if not cells or not body.strip():
        return False
    description = fact.description.strip()
    label_match = _FIELD.fullmatch(source)
    label = literal(label_match[1]) if label_match else ''
    for cell in cells.values():
        texts = _texts(cell)
        if any(_contains_statement(current, body) for current in texts):
            return True
        if (description and locate(body, description) is not None
                and any(_contains_statement(current, description) for current in texts)):
            return True
        # 선택한 셀에 실제로 연결된 근거만 인정하며, 일반적인 문구나 항목명만으로 복합 정책을 증명할 수 없다.
        for evidence in cell.evidence:
            quote = evidence.quote.strip()
            if not quote or literal(quote).rstrip(':：') == label:
                continue
            if _contains_statement(quote, source) or _contains_statement(quote, body):
                return True
            if (locate(body, quote) is not None
                    and any(_contains_statement(current, quote) for current in texts)):
                return True
    return False


# 정책 반영 검토에서 근거가 부족한 항목을 찾는다.
def policy_coverage_errors(verdict, segments, units, template, state, aliases):
    errors = []
    for entry in verdict.coverage:
        ref = entry.source_ref
        if ref not in units or not 0 <= ref < len(segments):
            continue
        for n, fact in enumerate(entry.facts, 1):
            if fact.disposition != 'represented':
                continue
            cells = {key: cell for target in fact.targets
                     for key, cell in read_cells(target, template, state, aliases).items()}
            if cells and not policy_fact_anchored(fact, segments[ref], units[ref], cells):
                errors.append(f'coverage_unanchored_policy_fact:source_ref={ref}:fact={n}')
    return errors


# 이 복구는 전체 정책을 정상으로 인정하지 않는다. 실제 누락이 이미 확인된
# 원문 번호의 불완전한 판정만 독립 정확성 검토로 보낸다.
INCOMPLETE_POLICY_REASON = ('일부 원문 조건은 누락으로 보고되었으며 나머지 조건의 직접 근거도 '
                            '확인되지 않아 전체 원문 정책을 독립 검토한다.')
_POLICY_REPAIR_TEXT_PATHS = frozenset({
    'policies.eligibility_and_permissions', 'policies.behavior_and_state_changes',
    'data_rules.storage_and_management', 'data_rules.input_validation',
    'data_rules.error_and_integrity_handling',
})


# 일부가 누락된 정책은 완료 처리하지 않고 검토 대상으로 남긴다.
def retain_incomplete_policy_units(verdict, segments, units, template, draft, state):
    if verdict.valid or not verdict.issues or not units:
        return verdict
    aliases = candidate_aliases(draft, state)
    entries = []
    issues = list(verdict.issues)
    changed = False
    for entry in verdict.coverage:
        ref = entry.source_ref
        facts = entry.facts
        if (ref not in units or not 0 <= ref < len(segments)
                or len(facts) < 2 or any(f.disposition not in ('represented', 'unresolved')
                    or not f.description.strip() or not f.reason.strip() for f in facts)):
            entries.append(entry)
            continue
        missing = [f for f in facts if f.disposition == 'unresolved']
        positive = [f for f in facts if f.disposition == 'represented']
        if (not missing or not positive
                or any(f.targets or not f.issue_indices or len(set(f.issue_indices)) != len(f.issue_indices)
                       for f in missing)
                or any(f.issue_indices or not f.targets for f in positive)):
            entries.append(entry)
            continue
        indices = sorted({i for f in missing for i in f.issue_indices})
        if (len(indices) != 1 or any(not 0 <= i < len(verdict.issues)
                or verdict.issues[i].kind != 'missing'
                or verdict.issues[i].source_indices != [ref]
                or len(verdict.issues[i].targets) != 1
                or any(t.action != 'upsert' or t.local_key is not None
                       or t.path not in _POLICY_REPAIR_TEXT_PATHS
                       or template.fields.get(t.path) != 'text'
                       for t in verdict.issues[i].targets)
                for i in indices)):
            entries.append(entry)
            continue
        unanchored = []
        invalid = False
        for fact in positive:
            reads = [read_cells(t, template, state, aliases) for t in fact.targets]
            if any(not cells or all(c.value == [] for c in cells.values()) for cells in reads):
                invalid = True
                break
            cells = {k: c for group in reads for k, c in group.items()}
            if not policy_fact_anchored(fact, segments[ref], units[ref], cells):
                unanchored.append(fact)
        if invalid or not unanchored:
            entries.append(entry)
            continue
        # 일부 사실이 누락된 연결 문장은 미완료로 처리하고 독립 검토기에 원문 전체를 제공한다.
        # 근거가 확인된 사실은 유지하고 불확실한 내용의 수정 대상을 임의로 만들지 않는다.
        incomplete = missing[0].model_copy(update={
            'description': units[ref], 'disposition': 'unresolved', 'targets': [],
            'reason': INCOMPLETE_POLICY_REASON, 'issue_indices': indices}, deep=True)
        entries.append(entry.model_copy(update={'facts': [f for f in positive if f not in unanchored] + [incomplete]}, deep=True))
        # 누락 대상과 번호는 그대로 유지한다. 독립 정확성 검토 및 이후 교정
        # 요청에 정확한 원문 전체를 전달하여 일부 조건만 반복 교정하지 않게 한다.
        idx = indices[0]
        original = verdict.issues[idx]
        issues[idx] = original.model_copy(update={'description': (
            original.description + '\n복합 원문 정책의 전체 보존 여부를 다시 확인한다. '
            '교정이 필요하면 기존 정상 조건과 함께 다음 원문 정책을 보존한다: ' + units[ref])}, deep=True)
        changed = True
    return verdict.model_copy(update={'coverage': entries, 'issues': issues}) if changed else verdict
