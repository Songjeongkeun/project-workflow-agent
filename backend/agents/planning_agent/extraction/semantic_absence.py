# 공식 입력 양식에 명시된 부재를 원문 근거로 확인한다.
from __future__ import annotations

from extraction.semantic_references import source_line_segments
from core.planning_schema import LABELS
from extraction.structured_contracts import issue_id, issue_locations
from storage.template_validator import validate_template


# 아래 두 필드는 업무 동작이나 결정이 아닌 문서 참고 정보에 대한 스키마 규칙이다.
# 업무·권한·출시·데이터·관계 필드는 여기에 추가하지 않는다.
_DOCUMENT_SLOTS = {
    'user_experience.design_links': 'list',
    'release_plan.glossary_and_references.url': 'text',
}

ABSENCE_GUIDANCE = (
    '명시적 부재, 미확정, 미기재, 실제 누락을 구분한다. 원문에 없는 기본값이나 null은 부재의 증거가 아니다. '
    '업무 동작·입력·출시 범위·권한·접근 금지·데이터 정책·관계의 부정이나 부재는 실제 요구사항으로 보존한다. '
    '명시적으로 미정인 결정은 미확정으로 유지하며 선택 여부를 추측하지 않는다. '
    '구현에 영향을 주지 않는 보조 문서 자료의 순수 부재(예: 별도 참고 자료가 없다는 안내)는 '
    '새 행이나 가짜 값으로 만들지 않는다. 그 사실 자체가 문서 안내라면 not_requirement로 분류한다. '
    '근거가 저장된 실제 빈 목록은 기존 반영 근거 규칙을 유지한다. '
    'source_document_absences가 있으면 Python이 공식 양식의 정확한 원문 번호, 보조 문서 필드, '
    '명시 부재 문구 및 현재 보조 자료의 공란을 확인한 읽기 전용 증명이다. '
    '해당 원문 번호의 순수 문서 안내는 실제 누락 오류로 만들지 않는다. '
    '이 증명은 빈 셀의 읽기 근거도, 교정 권한도, 전체 요구사항의 완전성 증명도 아니다. '
    '같은 줄의 다른 문장 및 다른 원문 번호의 실제 요구사항, 필수 자료, 모순과 누락은 모두 별도로 검토한다. '
    '교정 대상이 없다는 이유만으로 실제 누락을 제외하지 않는다.'
)


# 부재 선언을 비교할 수 있도록 문자열을 정리한다.
def _plain(text):
    return ' '.join(text.strip().rstrip('.。').split()).casefold()


# 문장이 독립적이고 명시적인 부재 선언인지 확인한다.
def _explicit_absence(value, label):
    value, label = _plain(value), _plain(label)
    if value in {'없음', '없다', '해당 없음', '해당없음', 'none', 'n/a', 'not applicable'}:
        return True
    endings = {' 없음', ' 없다', '은 없음', '는 없음', '이 없음', '가 없음',
               '은 없다', '는 없다', '이 없다', '가 없다'}
    return any(value == prefix + ending
               for prefix in (label, '별도 ' + label, '별도의 ' + label)
               for ending in endings)


# 해당 참고 정보 필드가 실제 저장 상태에서도 비어 있는지 검사한다.
def _slot_empty(path, kind, template, state):
    if template.fields.get(path) != kind:
        return False
    # 미해결 충돌로 내보낸 값이 숨겨질 수 있으므로 실제 저장 셀을 확인하고 충돌이 있는 항목은 확정하지 않는다.
    for question in [*state.questions, *state.deferred_questions]:
        if question.target is not None and question.target.path == path:
            return False
    for key, cell in state.cells.items():
        if key.partition('@')[0] != path:
            continue
        if cell.value is not None and cell.value != ('' if kind == 'text' else []):
            return False
    return True


# 공식 양식에서 근거가 확실한 문서 참고 정보의 부재를 찾는다.
def verified_document_absences(window, segments, template, state):
    try:
        validate_template(window)
    except (ValueError, OSError):
        return {}
    line_segments = source_line_segments(window, segments)
    if line_segments is None:
        return {}
    slots = {LABELS[path]: path for path in _DOCUMENT_SLOTS
             if _slot_empty(path, _DOCUMENT_SLOTS[path], template, state)}
    occurrences = {path: [] for path in slots.values()}
    offset = 0
    for line, parts in line_segments:
        if line and not line[0].isspace() and parts:
            label, sep, _ = line.replace('：', ':', 1).partition(':')
            label = label.strip()
            if sep and label in slots:
                head, delimiter, value = parts[0].replace('：', ':', 1).partition(':')
                path = slots[label]
                proof = None
                if delimiter and head.strip() == label and _explicit_absence(value, label):
                    proof = {'source_ref': offset, 'path': path, 'label': label, 'quote': parts[0]}
                occurrences[path].append(proof)
        offset += len(parts)
    return {proof['source_ref']: proof for group in occurrences.values()
            if group and all(proof is not None for proof in group) for proof in group}


# 누락 오류가 명시적인 참고 정보 부재로 정정 가능한지 확인한다.
def _eligible_issue(issue, proof):
    # 권한·보류 위치·불확실성·완료 기준·회귀 오류는 유지하며, 정확한 참고 정보의 부재만 나타내는 누락을 정리한다.
    if (issue.kind != 'missing' or issue_locations(issue) or issue._completion_gap
            or issue._completion_fact is not None or issue._pending_completion_overlap
            or issue._grounded_identity_targets or issue._original_description is not None
            or issue.source_indices != [proof['source_ref']]):
        return False
    # 업무 문장의 의미를 해석하지 않고 근거의 관련성을 확인한다.
    # 관련 없는 오류에 잘못 붙은 원문 번호만으로는 증명할 수 없다.
    desc = _plain(issue.description)
    label = _plain(proof['label'])
    return (label in desc or proof['path'].casefold() in desc) and any(
        marker in desc for marker in ('없', '부재', 'none', 'absence', 'not applicable', 'n/a'))


# 확실한 참고 정보 부재를 누락으로 오판한 검토 결과만 정리한다.
def reconcile_document_absences(verdict, ledger, proofs):
    if not proofs or not verdict.issues or verdict.valid:
        return verdict, ledger, []
    retired = set()
    replacements = {}
    records = []
    for ref, proof in proofs.items():
        entries = [(idx, row) for idx, row in enumerate(ledger) if row['source_ref'] == ref]
        if len(entries) != 1:
            continue
        idx, row = entries[0]
        if row['disposition'] not in ('unresolved', 'not_requirement') or row['targets']:
            continue
        # 검증된 기록은 독립적인 부재 선언만 설명해야 하며 관련 없는 요구사항이나 복합 요구사항은 제외한다.
        if (row['description'] != proof['quote']
                and not _explicit_absence(row['description'], proof['label'])):
            continue
        related = [issue for issue in verdict.issues if ref in issue.source_indices]
        # 같은 원문을 참조하더라도 서로 다른 사실일 수 있으므로 모호하거나 복합적인 경우 자동 해결하지 않는다.
        if len(related) != 1 or not _eligible_issue(related[0], proof):
            continue
        ids = {issue_id(issue) for issue in related}
        if row['disposition'] == 'unresolved':
            if not row['issue_ids'] or not set(row['issue_ids']) <= ids:
                continue
        elif row['issue_ids']:
            continue
        retired.update(ids)
        replacements[idx] = dict(row, description=proof['quote'], disposition='not_requirement',
                                 targets=[], issue_ids=[])
        records.append(dict(proof, issue_ids=sorted(ids)))
    if not retired:
        return verdict, ledger, []
    remaining = [issue for issue in verdict.issues if issue_id(issue) not in retired]
    return (verdict.model_copy(update={'valid': not remaining, 'issues': remaining}),
            [replacements.get(i, row) for i, row in enumerate(ledger)], records)
