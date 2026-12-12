# 저장된 데이터 항목의 필수 여부와 조건을 조회한다.
from __future__ import annotations

import re

from core.planning_logic import review_segments

# 기존 purpose 문장과 공식 입력 Parser가 input_validation에 기록한 이름: 조건을 읽는다.
# 조건이 불명확하거나 무조건 필수/선택이면 추측하지 않는다.
_CONDITIONAL = re.compile(
    r'(?P<condition>.+?(?:\s+(?:시|때|경우|후|전)|에서|에만|에 한해))'
    r'\s+(?P<kind>필수|선택)(?:이다|입니다)?'
)
_UNCONDITIONAL = re.compile(r'^(?:모든|항상|무조건|어떤|어느)(?:\s|$)')
_UNDECIDED = re.compile(r'(?:필수\s*여부|필수\s*조건)(?:는|가|은|이)?\s*(?:미정(?:이다|입니다)?|미확정(?:이다|입니다)?|아직\s*결정되지\s*않음)')


# 문장이 조건부 필수 또는 선택 규칙인지 확인한다.
def _condition(text):
    text = text.strip().rstrip('.。').strip()
    match = _CONDITIONAL.fullmatch(text)
    if match and not _UNCONDITIONAL.match(text):
        return match['kind'], text
    return None


# 데이터 항목 이름이 정확히 일치하는 조건 규칙을 찾는다.
def named_conditional_lines(name, input_validation):
    if not isinstance(name, str) or not name.strip() or not isinstance(input_validation, str):
        return ()
    prefix = name.strip() + ': '
    # 이름 구분자가 두 번 나오면 조건의 소유 항목이 모호해진다(예: 값: 세부: 조건).
    # 다른 행의 규칙을 수정하지 말고 의미 검토 대상으로 남긴다.
    return tuple(line for line in input_validation.splitlines()
                 if line.strip().startswith(prefix)
                 and ': ' not in line.strip()[len(prefix):]
                 and _condition(line.strip()[len(prefix):]))


# 기존 데이터 목적과 입력 검증에서 조건부 필수·선택 문구를 찾는다.
def conditional_statements(row: dict, input_validation=None) -> tuple[tuple[str, str], ...]:
    if row.get('required') is not None:
        return ()
    purpose = row.get('purpose')
    statements = review_segments(purpose) if isinstance(purpose, str) else []
    name = row.get('name')
    statements += [line.strip()[len(name.strip()) + 1:] for line in named_conditional_lines(name, input_validation)]
    return tuple(dict.fromkeys(match for text in statements if (match := _condition(text))))


# 필수 여부를 조건부 필수·선택·미정 등 읽기 쉬운 값으로 표시한다.
def required_display(row: dict, input_validation=None) -> bool | str | None:
    required = row.get('required')
    if required is not None:
        return required
    statements = conditional_statements(row, input_validation)
    if statements:
        kinds = {kind for kind, _ in statements}
        label = ('조건부 필수·선택' if len(kinds) > 1 else
                 '조건부 필수' if '필수' in kinds else '조건부 선택')
        return label + ' (' + '; '.join(text for _, text in statements) + ')'
    purpose = row.get('purpose')
    if isinstance(purpose, str) and any(_UNDECIDED.fullmatch(part.strip().rstrip('.。'))
                                        for part in review_segments(purpose)):
        return '미정'
    return '미확인'


# 데이터 항목의 변경이나 삭제에 맞춰 이름으로 연결된 조건 규칙을 정리한다.
def reconcile_named_conditions(before, result, source, start, end, trace=None):
    from core.planning_schema import Target
    from core.planning_logic import save_value
    from storage.evidence_store import current_source_evidence
    path = 'data_rules.input_validation'
    parent = 'data_rules.fields'
    prior, current = before.cells.get(path), result.state.cells.get(path)
    if not prior or not current or not isinstance(prior.value, str) or not isinstance(current.value, str):
        return []
    replacements = {}
    proofs = []
    actions = []
    for rid, old in before.rows.items():
        if old.path != parent:
            continue
        new = result.state.rows.get(rid)
        required_key = parent + '.required@' + rid
        old_required = before.cells.get(required_key)
        new_required = result.state.cells.get(required_key)
        boolean_change = (new is not None and old_required != new_required and new_required is not None
                          and type(new_required.value) is bool)
        if new is not None and new.label == old.label and not boolean_change:
            continue
        # 같은 이름의 새 행이 있으면 기존 규칙도 유효할 수 있으므로 의미 검토에서 판단한다.
        if new is None and any(row.path == parent and row.label == old.label for row in result.state.rows.values()):
            continue
        # 실제 행·이름·필수 여부 변경에서 기록한 현재 원문 근거를 재사용한다.
        keys = {parent + '.name@' + rid, required_key}
        changes = [change for change in result.state.changes[len(before.changes):] if change.target.key() in keys]
        refs = [ref for change in changes for ref in change.evidence
                if current_source_evidence(ref, source, start, end)]
        # 필수 여부 미설정은 변경 이력 없이 기록됐을 수 있다.
        if boolean_change:
            refs.extend(ref for ref in new_required.evidence
                        if current_source_evidence(ref, source, start, end))
        if not refs:
            continue
        for line in named_conditional_lines(old.label, prior.value):
            if line not in current.value.splitlines():
                continue
            if new is None or boolean_change:
                replacement = None
            else:
                replacement = new.label + line.strip()[len(old.label.strip()):]
            replacements[line] = replacement
            actions.append({'row_id': rid, 'before': line, 'after': replacement})
            proofs.extend(ref for ref in refs if ref not in proofs)
    if replacements:
        lines = []
        existing = set(current.value.splitlines()) - set(replacements)
        for raw in current.value.splitlines(keepends=True):
            line = raw.rstrip('\r\n')
            if line not in replacements:
                lines.append(raw)
                continue
            replacement = replacements[line]
            if replacement is not None and replacement not in existing:
                lines.append(replacement + raw[len(line):])
                existing.add(replacement)
        value = ''.join(lines)
        if not value.strip():
            value = None
        evidence = [*current.evidence, *(ref for ref in proofs if ref not in current.evidence)]
        save_value(result.state, Target(path=path), current, value, evidence, True)
        if trace:
            trace('named_condition_dependencies', {'actions': actions})
    return actions
