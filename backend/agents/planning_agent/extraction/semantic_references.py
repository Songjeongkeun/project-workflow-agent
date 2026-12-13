# 실제 원문·필드·행에 읽기 참조를 부여하고 모델이 제출한 참조를 기존 대상으로 연결한다.

from __future__ import annotations
import re
from core.planning_logic import locate, review_segments
from core.planning_schema import (
    CoverageTarget,
    FEATURE_LINK_PATHS,
    evidence_backed_empty_list,
    IDENTITIES,
    SYSTEM_OWNED_PATHS,
    Target,
    compact,
    identity,
    row_matches,
)
from extraction.structured_candidate import normalized_feature_keys
from extraction.structured_contracts import issue_id, issue_locations


# 교정 대상만 정규화한다. 공백/명시적인 나열 구분자 이외의 의미 유사도는 사용하지 않는다.
# 특정 행을 모델 입력에서 사용할 임시 참조와 연결한다.
def semantic_row_alias(value):
    return identity(re.sub(r'\s+및\s+|[·ㆍ]', '·', value))

# 검토 대상 행의 임시 참조와 실제 ID 대응표를 만든다.
def semantic_row_aliases(draft, parent, existing_state=None):
    rows = {}
    identities = {}
    for item in draft.fields:
        if item.local_key and item.path.rpartition('.')[0] == parent:
            labels = rows.setdefault(item.local_key, {item.local_key})
            if item.path == parent + '.' + IDENTITIES[parent] and isinstance(item.value, str):
                labels.add(item.value)
                identities[item.local_key] = item.value
    # 현재 초안과 연결된 공개 ID만 별칭으로 사용한다. 이전 원문 구간의 행은 수정하지 않는다.
    if existing_state is not None:
        for rid, row in existing_state.rows.items():
            if row.path != parent:
                continue
            matches = [k for k, label in identities.items() if identity(label) == identity(row.label)]
            if len(matches) == 1:
                rows[matches[0]].add(rid)
                if rid in existing_state.public_ids:
                    rows[matches[0]].add(existing_state.public_ids[rid])
    return rows

# 실제 행 ID 또는 유일한 별칭으로 검토 대상의 키를 찾는다.
def semantic_row_key(rows, key):
    # 검토 계약이 요구하는 실제 초안 키를 우선한다. 다른 형태는 유일할 때만 허용한다.
    if key in rows:
        return key, False
    exact = {k for k, labels in rows.items() if key in labels}
    if exact:
        return (next(iter(exact)), False) if len(exact) == 1 else (key, True)
    matches = {k for k, labels in rows.items() if any(semantic_row_alias(v) == semantic_row_alias(key) for v in labels)}
    return (next(iter(matches)), False) if len(matches) == 1 else (key, len(matches) > 1)

# 의미 검토 응답의 중복·대상 표기를 기존 계약으로 정리한다.
def normalize_semantic_verdict(verdict, draft, template, existing_state=None):
    # 모호한 대상은 복구 권한으로 사용하지 않되 검토 메시지는 남긴다.
    result = verdict.model_copy(deep=True)
    aliases = {}
    for issue in result.issues:
        original_id = issue_id(issue)
        original = issue_locations(issue)
        targets = []
        for raw in original:
            target = raw.model_copy(deep=True)
            parent = target.path if target.path in template.rows else target.path.rpartition('.')[0]
            if parent in template.rows and target.local_key:
                if parent not in aliases:
                    aliases[parent] = semantic_row_aliases(draft, parent, existing_state)
                key, ambiguous = semantic_row_key(aliases[parent], target.local_key)
                if ambiguous or (key != target.local_key and (target.path in template.rows
                        or (issue.kind == 'missing' and target.path == parent + '.' + IDENTITIES[parent]))):
                    continue
                target.local_key = key
            targets.append(target)
        if tuple(targets) != original:
            issue._stable_id = original_id
        if issue._held_targets:
            # 읽기 위치도 같은 별칭 규칙을 사용하되 교정 권한을 복원하지 않는다.
            issue._held_targets = tuple(targets)
        else:
            issue.targets = targets
    return result

# 검토에서 지정한 행을 실제 대상 ID로 정규화한다.
def normalize_semantic_row_targets(patch, draft, allowed, template, existing_state=None):
    result = patch.model_copy(deep=True)
    aliases = {}
    for items, action in ((result.upsert, 'upsert'), (result.remove, 'remove')):
        for item in items:
            parent = item.path.rpartition('.')[0]
            if parent not in template.rows or not item.local_key:
                continue
            if parent not in aliases:
                aliases[parent] = semantic_row_aliases(draft, parent, existing_state)
            key, ambiguous = semantic_row_key(aliases[parent], item.local_key)
            if not ambiguous and (item.path, key, action) in allowed:
                item.local_key = key
    return result

# 추출 후보 행의 지역 키와 기존 ID 대응표를 구성한다.
def candidate_aliases(draft, state):
    aliases = {}
    for f in draft.fields:
        parent, _, leaf = f.path.rpartition('.')
        if parent in IDENTITIES and leaf == IDENTITIES[parent] and f.local_key and isinstance(f.value, str):
            matches = {rid for rid, row in state.rows.items() if row.path == parent and identity(row.label) == identity(f.value)}
            if len(matches) == 1:
                aliases[(parent, compact(f.local_key))] = next(iter(matches))
    return aliases

# 후보 초안의 실제 행과 값을 검토용으로 나열한다.
def candidate_rows(draft, state, template=None):
    aliases = candidate_aliases(draft, state)
    paths = sorted(template.fields if template else {k.partition('@')[0] for k in state.cells})
    return [{'path': row.path, 'internal_id': rid, 'public_id': state.public_ids.get(rid),
             'name': row.label, 'readable_fields': [p for p in paths if p.rpartition('.')[0] == row.path and _readable_cell(p, rid, state)],
             'local_keys': [k for (p,k), v in aliases.items() if p == row.path and v == rid]}
            for rid, row in state.rows.items()]

# 공식 양식의 줄별 분절과 전체 분절이 일치할 때만 원문 번호를 재사용한다.
def source_line_segments(window, segments):
    lines = window.strip().splitlines()
    parts = [review_segments(line) for line in lines]
    if [part for group in parts for part in group] != list(segments):
        return None
    return list(zip(lines, parts))

# 원문 인용에 대응하는 문장 번호를 수집한다.
def quote_indices(quotes, segments):
    return sorted({i for i, segment in enumerate(segments) for q in quotes if q.strip() and locate(segment, q.strip()) is not None})

# 후보 초안의 값·행·근거를 검토 입력으로 구성한다.
def review_draft(draft, segments):
    # 링크는 읽기용 value로도 보여 준다. 저장 자료형이나 내부 키는 바꾸지 않는다.
    result = []
    for f in draft.fields:
        row = f.model_dump(mode='json', exclude={'quotes'})
        if f.path in FEATURE_LINK_PATHS:
            row['value'] = normalized_feature_keys(f) or []
        row['source_refs'] = quote_indices(f.quotes, segments)
        result.append(row)
    return result

# 검토 근거로 읽을 수 있는 실제 셀인지 확인한다.
def _readable_cell(path, item, state):
    # 미기재/default는 제외하고 근거 있는 명시적 빈 목록과 false는 인정한다.
    if path in SYSTEM_OWNED_PATHS:
        return False
    cell = state.cells.get(Target(path=path, item=item).key())
    return bool(cell is not None and cell.evidence and cell.value is not None and cell.value != '' and (cell.value != [] or evidence_backed_empty_list(path, cell)))

# 각 행의 실제 필드에 읽기 참조를 부여한다.
def row_read_targets(target, template, state, aliases):
    # 행 참조를 검증하기 위한 실제 근거 필드 목록. 교정 권한에는 사용하지 않는다.
    if target.path not in template.rows or not target.item:
        return []
    matches = row_matches(state, target.path, target.item, aliases)
    if len(matches) != 1:
        return []
    rid = next(iter(matches))
    return [CoverageTarget(path=p, item=rid) for p in template.fields
            if p.rpartition('.')[0] == target.path and _readable_cell(p, rid, state)]

# 검토 참조가 가리키는 현재 상태의 위치를 찾는다.
def actual_location(target, template, state, aliases):
    # 조회와 검증이 서로 다른 규칙을 적용하지 않도록 공통 함수를 사용한다.
    return bool(read_cells(target, template, state, aliases))

# 읽기 가능한 실제 필드/행에 요청 단위의 불변 번호를 부여한다. 목록 자체는 제외한다.
def coverage_read_catalog(template, state, aliases):
    locations = []
    for path in sorted(template.fields):
        parent = path.rpartition('.')[0]
        items = sorted(rid for rid, row in state.rows.items() if row.path == parent) if parent in template.rows else [None]
        for item in items:
            target = CoverageTarget(path=path, item=item)
            if actual_location(target, template, state, aliases):
                locations.append(target)
    for rid, row in sorted(state.rows.items()):
        target = CoverageTarget(path=row.path, item=rid)
        if actual_location(target, template, state, aliases):
            locations.append(target)
    return [{'ref': f'T{i:04d}', **t.model_dump(mode='json')} for i, t in enumerate(locations, 1)]

# 기존 읽기 카탈로그에서 재판정에 허용된 path/item 조합을 간결하게 제공한다.
def assessment_read_locations(template, state, aliases):
    grouped = {}
    for target in coverage_read_catalog(template, state, aliases):
        grouped.setdefault(target['path'], []).append(target['item'])
    return grouped


# 재판정의 읽기 참조만 기존 실제 셀 단위로 정규화한다.
def normalize_assessment_locations(response, template, state, aliases):
    # 단일 목록의 원소는 행 ID가 아니다. 실제 저장된 유일한 문자열 원소를
    # 정확히 인용한 경우에만 동일 셀의 정식 참조(item=null)로 환원한다.
    # 행·기능 관계·시스템 필드·빈 값·불명확한 문자열은 기존 검증에 맡긴다.
    assessments = []
    changed = False
    for assessment in response.assessments:
        locations = []
        for loc in assessment.locations:
            parent = loc.path.rpartition('.')[0]
            if (loc.item and loc.path not in template.rows and parent not in template.rows
                    and template.fields.get(loc.path) == 'list'
                    and loc.path not in FEATURE_LINK_PATHS
                    and loc.path not in SYSTEM_OWNED_PATHS):
                canonical = CoverageTarget(path=loc.path, item=None)
                cells = read_cells(canonical, template, state, aliases)
                cell = cells.get(Target(path=loc.path).key())
                if (cell is not None and isinstance(cell.value, list)
                        and sum(isinstance(value, str) and value == loc.item for value in cell.value) == 1
                        and loc.item in assessment.current_claim):
                    loc = canonical
                    changed = True
            locations.append(loc)
        assessments.append(assessment.model_copy(update={'locations': locations})
                           if locations != assessment.locations else assessment)
    return response.model_copy(update={'assessments': assessments}) if changed else response


# 반영 여부 검증에 필요한 실제 셀과 근거를 구성한다.
def coverage_validation_view(verdict, template, state, aliases):
    # 공통 검증기는 그대로 유지하고 의미 검토의 읽기 전용 행 참조만 펼친다.
    # 원래 참조는 ledger에 그대로 남겨 모든 하위 필드가 사실을 입증한다고 주장하지 않는다.
    result = verdict.model_copy(deep=True)
    for entry in result.coverage:
        for fact in entry.facts:
            if fact.disposition != 'represented':
                continue
            targets = []
            for target in fact.targets:
                expanded = row_read_targets(target, template, state, aliases)
                targets.extend(expanded or [target])
            fact.targets = targets
    return result

# 수정 전후 같은 내용인 행을 보존 확인용으로 읽는다.
def unchanged_read_row(target, template, state, aliases, previous_state, previous_aliases):
    # 교정된 행 전체를 기존 오판의 증거로 쓰지 않는다. 구체적인 기존 필드를 지정해야 한다.
    before = row_read_targets(target, template, previous_state, previous_aliases)
    after = row_read_targets(target, template, state, aliases)
    return bool(before and before == after and all(
        previous_state.cells.get(Target(path=t.path, item=t.item).key()) == state.cells.get(Target(path=t.path, item=t.item).key())
        for t in before))

# 유효하고 근거 있는 실제 셀만 조회한다. 전체 목록은 근거 위치가 아니다.
def read_cells(target, template, state, aliases):
    if target.path in template.rows:
        return {Target(path=t.path, item=t.item).key(): state.cells[Target(path=t.path, item=t.item).key()]
                for t in row_read_targets(target, template, state, aliases)}
    if target.path not in template.fields or target.path in SYSTEM_OWNED_PATHS:
        return {}
    parent = target.path.rpartition('.')[0]
    item = target.item
    if parent in template.rows:
        matches = row_matches(state, parent, item or '', aliases)
        if len(matches) != 1:
            return {}
        item = next(iter(matches))
    elif item is not None:
        return {}
    if not _readable_cell(target.path, item, state):
        return {}
    key = Target(path=target.path, item=item).key()
    return {key: state.cells[key]}

# 읽은 셀의 근거와 연결된 원문 번호를 수집한다.
def source_indices_for_cells(cells, segments):
    quotes = [e.quote for cell in cells for e in cell.evidence]
    return set(quote_indices(quotes, segments)) | {n for n, seg in enumerate(segments)
            if any(locate(q, seg) is not None for q in quotes)}


# 검토에서 참조한 저장 필드의 실제 원문 번호를 모은다.
def read_source_indices(locations, template, state, aliases, segments):
    return source_indices_for_cells(
        (cell for loc in locations for cell in read_cells(loc, template, state, aliases).values()),
        segments)

# 검토 중에도 동일한 대상을 가리키는 읽기 위치를 구성한다.
def stable_location(target, template, state, aliases, previous_state, previous_aliases):
    before = read_cells(target, template, previous_state, previous_aliases)
    after = read_cells(target, template, state, aliases)
    return bool(before and before == after)

# 미해결 위치는 '없음'을 설명하는 읽기 참조다. 쓰기 권한/반영 증거가 아니다.
def pending_location(target, issue, template, state, aliases):
    if issue is None or target.path in SYSTEM_OWNED_PATHS:
        return False
    if target.path not in template.rows and target.path not in template.fields:
        return False
    parent = target.path if target.path in template.rows else target.path.rpartition('.')[0]
    if parent not in template.rows and target.item is not None:
        return False
    for t in issue_locations(issue):
        group = t.path if t.path in template.rows else t.path.rpartition('.')[0]
        if target.path != t.path and not (parent in template.rows and parent == group):
            continue
        if target.item is None:
            # collection 전체는 그 collection이 실제 해당 오류의 저장 예정 영역일 때만 허용.
            if target.path in template.rows or parent not in template.rows:
                return True
            continue
        if target.item == t.local_key:
            return True
        if parent in template.rows and t.local_key:
            a = row_matches(state, parent, target.item, aliases)
            b = row_matches(state, parent, t.local_key, aliases)
            if len(a) == 1 and a == b:
                return True
    # 다른 실제 위치의 참고 정보는 허용하되 반영 완료 근거로 사용하지 않는다.
    return actual_location(target, template, state, aliases)


# 근거 비교에 공통으로 쓰는 보수적 문자열 정규화.
# 검토 대상 값을 직접 비교 가능한 문자열로 나타낸다.
def literal(text):
    return re.sub(r'\s+', '', text.strip().rstrip('.!?。！？')).casefold()

