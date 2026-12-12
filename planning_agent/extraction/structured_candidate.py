# 구조화 추출 후보를 정규화하고 원문 인용·필드·기능 참조 및 구조 교정을 검증한다.

from __future__ import annotations
import re
from core.planning_logic import Source, TurnResult, locate
from core.planning_schema import (
    Cell,
    Evidence,
    FEATURE_LINK_PATHS,
    IDENTITIES,
    ProjectState,
    Row,
    SYSTEM_OWNED_PATHS,
    Target,
    Template,
    ensure_public_ids,
    identity,
    validate_public_ids,
    validate_state,
)
from extraction.structured_contracts import (
    DraftInspection,
    StructuredDraft,
    StructuredField,
    StructuredPatch,
)


# 원문이 해당 필드의 빈 값을 명시했는지 확인한다.
def _explicit_empty_field(field):
    # 명시적으로 근거가 있는 빈 목록과 미기재/삭제를 구분한다.
    return (field.path not in FEATURE_LINK_PATHS and field.path not in SYSTEM_OWNED_PATHS
            and field.mode == 'set' and field.value == [] and bool(field.quotes)
            and all(q.strip() for q in field.quotes))


# 기존 초안에 교정안 적용. 지정되지 않은 필드는 그대로 남김
# 구조화 교정의 허용된 추가·변경·삭제를 후보 초안에 적용한다.
def apply_patch(draft: StructuredDraft, patch: StructuredPatch) -> StructuredDraft:
    from extraction.response_normalization import unique
    records = {(f.path, f.local_key):f.model_copy(deep=True) for f in draft.fields}
    if len(records)!=len(draft.fields):
        raise ValueError('원본 초안에 중복 필드가 있어.')
    removals = unique((r.path,r.local_key) for r in patch.remove)
    updates={}
    for raw in patch.upsert:
        item=raw.model_copy(deep=True)
        target=(item.path,item.local_key)
        if item.path in FEATURE_LINK_PATHS:
            refs=normalized_feature_keys(item)
            if refs is None:raise ValueError('invalid_feature_link_format:'+str(target))
            item.value=None;item.feature_keys=refs
        item.quotes=unique(item.quotes)
        empty=(item.value is None or isinstance(item.value,str) and not item.value.strip()
               or isinstance(item.value,list) and not item.value) and not item.feature_keys
        if empty and target in records and not (_explicit_empty_field(item) and records[target].value == []):
            raise ValueError('explicit_removal_required:'+str(target))
        previous=updates.get(target)
        if previous is not None:
            old=previous.model_dump(exclude={'quotes'})
            new=item.model_dump(exclude={'quotes'})
            if old!=new or type(previous.value) is not type(item.value):
                raise ValueError('conflicting_patch_updates:'+str(target))
            previous.quotes=unique([*previous.quotes,*item.quotes])
        else:updates[target]=item
    if set(removals)&set(updates):
        raise ValueError('교정 대상의 제거와 수정을 동시에 요청했어.')
    for target in removals:
        if target not in records:
            raise ValueError('존재하지 않는 교정 삭제 대상이야: '+str(target))
        del records[target]
    records.update(updates)
    return StructuredDraft(fields=list(records.values()))

# 의미 교정에서 같은 필드를 삭제와 추가로 동시에 표현한 경우 정규화
# 의미 교정을 실제 초안 경로와 동일한 작업 표현으로 정리한다.
def canonical_semantic_patch(draft: StructuredDraft, patch: StructuredPatch) -> StructuredPatch:
    updated = {(f.path, f.local_key) for f in patch.upsert}
    removed = {(f.path, f.local_key) for f in patch.remove}
    existing = {(f.path, f.local_key) for f in draft.fields}
    overlapping = updated & removed
    if not overlapping or not overlapping <= existing:
        return patch
    return StructuredPatch(remove=[r for r in patch.remove if (r.path, r.local_key) not in overlapping],
                           upsert=[f.model_copy(deep=True) for f in patch.upsert])

# 기능 연결 키가 value와 feature_keys 양쪽에 존재할 때 충돌 없이 통일함
# 후보 기능의 지역 키와 실제 식별값 대응표를 만든다.
def normalized_feature_keys(field):
    from extraction.response_normalization import normalize_initial_value, unique
    value, _, error = normalize_initial_value(field.path, 'list', field.value)
    if error:
        return None
    keys = field.feature_keys
    if keys and value and set(keys) != set(value):
        return None
    return unique(keys or value or [])

# 기존 공개·내부 기능 ID를 후보 초안의 실제 지역 키로 연결한다.
def normalize_correction_feature_references(patch, draft, previous_state):
    from core.planning_schema import row_matches
    from extraction.response_normalization import unique
    result = patch.model_copy(deep=True)
    features = [f for f in draft.fields if f.path == 'release_scope.features.name' and f.local_key]
    local = {f.local_key for f in features}
    ambiguous_targets = set()
    # 기존 기능의 공개 ID 또는 행 ID를 실제 후보 키로 연결한다.
    def resolve(key, target):
        if not re.fullmatch(r'(?:FEAT|SCR)-[0-9]+|R[0-9]+', key, re.I):
            return key
        matches = row_matches(previous_state, 'release_scope.features', key)
        if len(matches) > 1:
            ambiguous_targets.add(target)
            return key
        if not matches:
            return key
        rid = next(iter(matches))
        keys = {f.local_key for f in features if isinstance(f.value, str)
                and identity(f.value) == identity(previous_state.rows[rid].label)}
        if len(keys) > 1 or key in local and keys != {key}:
            
            
            ambiguous_targets.add(target)
            return key
        return next(iter(keys)) if keys else previous_state.public_ids.get(rid, key)
    for f in result.upsert:
        if f.path not in FEATURE_LINK_PATHS:
            continue
        target = (f.path, f.local_key)
        
        if isinstance(f.value, str):
            f.value = resolve(f.value, target)
        elif isinstance(f.value, list):
            f.value = unique(resolve(k, target) for k in f.value)
        f.feature_keys = unique(resolve(k, target) for k in f.feature_keys)
    return result, ambiguous_targets


# 초기 추출 필드를 하나씩 검사하고 안전하게 정규화하며 오류를 수집
# 초기 추출/교정의 인용 표기 차이만 복원한다. 값의 의미 검토와 전역 locate는 변경하지 않는다.
# 임의 유사도 매칭은 하지 않고, 실제 원문에 있는 하나의 구절만 선택한다.
_QUOTE_ELLIPSIS = re.compile(r'(?<!\.)\.{3}(?!\.)|…+')

_QUOTE_ENDINGS = (('할 수 있다', '할 수 있어', '할 수 있습니다'),
                  ('해야 한다', '해야 해', '해야 합니다'),
                  ('할 수 없다', '할 수 없어', '할 수 없습니다'),
                  ('하지 않는다', '하지 않아', '하지 않습니다'),
                  ('되어 있다', '되어 있어', '되어 있습니다'))

# 실제 원문 인용을 반환한다. 불확실하거나 내용이 달라지면 None.
def resolve_initial_quote(window, quote, segments=None):
    stripped = quote.strip()
    if not stripped:
        return None
    # 기존에 유효하던 인용은 이전과 동일하게 유지한다.
    if locate(window, stripped) is not None:
        return quote
    if segments is None:
        from core.planning_logic import review_segments
        segments = review_segments(window)
    parts = [part.strip() for part in _QUOTE_ELLIPSIS.split(stripped)]
    if len(parts) > 1:
        # 생략 앞뒤 모두 충분한 실제 문구가 있어야 하며, 같은 문장 안에서 순서가 맞아야 한다.
        if any(len(re.sub(r'\s', '', part)) < 4 for part in parts):
            return None
        matches = []
        for sentence in segments:
            spans = [locate(sentence, part) for part in parts]
            if all(span is not None for span in spans) and all(
                    a[1] < b[0] for a, b in zip(spans, spans[1:])):
                matches.append(sentence)
        # 생략된 내용까지 포함한 원문 전체 문장을 저장한다. 복수 문장은 추측하지 않는다.
        return matches[0] if len(matches) == 1 else None

    # 종결 마침표 하나 및 정해진 동등 종결 표현만 유연하게 비교한다.
    # 부정/숫자/단위/조사 등 임의 글자 치환은 하지 않는다.
    def surface(text):
        text = text.strip()
        if text.endswith('.') and not text.endswith('..'):
            text = text[:-1]
        # 한글 사이의 가로 공백 및 연속 공백만 정리한다. 숫자 사이 공백은 유지한다.
        text = re.sub(r'(?<=[가-힣])[ \t]+(?=[가-힣])', '', text)
        return re.sub(r'[ \t]+', ' ', text)

    query = surface(stripped)
    if len(query) < 4:
        return None
    # 원문 필드에 연결할 수 있는 정확한 근거 후보를 모은다.
    def variants(text):
        result = {text}
        for group in _QUOTE_ENDINGS:
            endings = tuple(surface(item) for item in group)
            for ending in endings:
                if text.endswith(ending):
                    result.update(text[:-len(ending)] + other for other in endings)
        return result

    # 전체 문장의 표기만 비교한다. 문장 중간의 일부를 잘라 의미를 바꾸지 않는다.
    matches = [sentence for sentence in segments if query in variants(surface(sentence))]
    return matches[0] if len(matches) == 1 else None

# 후보 검사 결과의 중복과 대상 표기를 정리한다.
def _normalize_report(template, base, draft, source, start, end):
    from extraction.response_normalization import unique, normalize_initial_value
    fields = {}
    groups = {}
    report = DraftInspection(StructuredDraft(fields=[]), [], [])
    window = source.text[start:end]
    from core.planning_logic import review_segments
    segments = review_segments(window)
    quote_cache = {}
    known_local = {f.local_key for f in draft.fields if f.path == 'release_scope.features.name' and f.local_key}
    known_public = {v for v in base.public_ids.values() if v.startswith('FEAT-')}
    # 현재 초안에 명시된 기능명은 하나의 행 키와 정확히 연결될 때만 별칭으로 사용한다.
    feature_names = {}
    for f in draft.fields:
        if (f.path == 'release_scope.features.name' and f.local_key
                and isinstance(f.value, str) and f.value.strip()):
            feature_names.setdefault(identity(f.value), set()).add(f.local_key)
    ambiguous = known_local & known_public
    for key in sorted(ambiguous):
        affected = [(f.path, f.local_key) for f in draft.fields
                    if f.path.rpartition('.')[0] == 'release_scope.features' and f.local_key == key]
        report.add('ambiguous_local_and_public_feature_key:' + key, affected)
    for i, raw in enumerate(draft.fields):
        f = raw.model_copy(deep=True)
        path = f.path
        parent, _, leaf = path.rpartition('.')
        marker = (path, f.local_key)
        where = f'field[{i}]:{path}'
        kind = template.fields.get(path)
        is_identity = parent in template.rows and leaf == IDENTITIES[parent]
        errors = []
        if kind is None or path in SYSTEM_OWNED_PATHS:
            errors.append('unknown_or_system_path')
        if parent in template.rows:
            if not f.local_key or not f.local_key.strip():
                errors.append('missing_row_key')
        elif f.local_key is not None:
            errors.append('scalar_has_row_key')

        resolved_quotes = []
        for quote in f.quotes:
            if quote not in quote_cache:
                quote_cache[quote] = resolve_initial_quote(window, quote, segments)
            resolved = quote_cache[quote]
            if resolved is None:
                errors.append('invalid_quote')
            else:
                resolved_quotes.append(resolved)
                if resolved != quote:
                    report.conversions.append({'path': path, 'key': f.local_key,
                                               'kind': 'source_quote_restored',
                                               'before': quote, 'after': resolved})
        f.quotes = unique(resolved_quotes)
        f.feature_keys = unique(f.feature_keys)
        empty = f.value is None or isinstance(f.value, str) and not f.value.strip() or isinstance(f.value, list) and not f.value
        if kind is not None:
            if f.mode == 'append' and (kind == 'bool' or path in FEATURE_LINK_PATHS or is_identity):
                errors.append('invalid_append_type')
            if empty and path not in FEATURE_LINK_PATHS:
                if is_identity:
                    errors.append('empty_identity')
                if f.mode != 'set' or f.value is not None and not (kind == 'text' and isinstance(f.value, str) or kind == 'list' and isinstance(f.value, list)):
                    errors.append('empty_value_type_or_mode')
            else:
                f.value, conversion, error = normalize_initial_value(path, kind, f.value)
                if error:
                    errors.append(error)
                elif conversion:
                    report.conversions.append({'path': path, 'key': f.local_key, 'kind': conversion})
        if path in FEATURE_LINK_PATHS:
            refs = normalized_feature_keys(f)
            if refs is None:
                errors.append('invalid_feature_link_format')
            else:
                f.value = None
                f.feature_keys = refs
        if f.feature_keys:
            resolved = []
            for key in f.feature_keys:
                if key in ambiguous:
                    errors.append('ambiguous_feature_reference:' + key)
                elif key in known_local or key in known_public:
                    resolved.append(key)
                else:
                    # 내부 키/공개 ID가 아닌 경우에만 정확한 표시 이름으로 조회한다.
                    matches = (set() if re.fullmatch(r'(?:FEAT|SCR)-[0-9]+|R[0-9]+', key, re.I)
                               else feature_names.get(identity(key), set()))
                    if len(matches) == 1 and not (matches & ambiguous):
                        resolved.append(next(iter(matches)))
                    elif matches:
                        errors.append('ambiguous_feature_reference:' + key)
                    else:
                        errors.append('unknown_feature_reference:' + key)
            f.feature_keys = unique(resolved)
        if (not empty or f.feature_keys) and not raw.quotes:
            errors.append('missing_evidence')
        if errors:
            for error in unique(errors):
                report.add(where + ':' + error, [marker])
            continue

        if f.feature_keys:
            relation = parent + '.related_features'
            if relation in FEATURE_LINK_PATHS and relation in template.fields:
                groups.setdefault((relation, f.local_key), []).append((f.feature_keys, f.quotes, marker))
                if path != relation:
                    f.feature_keys = []
            elif path not in FEATURE_LINK_PATHS:
                f.feature_keys = []
        if path not in FEATURE_LINK_PATHS and empty and not (kind == 'list' and _explicit_empty_field(f)):
            continue
        if path in FEATURE_LINK_PATHS and not f.feature_keys:
            continue
        old = fields.get(marker)
        if old is None:
            fields[marker] = f
            continue
        same = (old.mode == f.mode and type(old.value) is type(f.value)
                and (old.value == f.value or path == 'release_scope.supported_platforms'
                     and isinstance(old.value, list) and set(old.value) == set(f.value))
                and set(old.feature_keys) == set(f.feature_keys))
        if not same:
            report.add(where + ':duplicate_field_conflict', [marker])
        else:
            old.quotes = unique([*old.quotes, *f.quotes])
    for (path, key), carriers in groups.items():
        sets = [set(refs) for refs, _, _ in carriers]
        if any(refs != sets[0] for refs in sets[1:]):
            report.add(f'{path}@{key}:conflicting_feature_carriers', [(path, key), *(marker for _, _, marker in carriers)])
            continue
        refs = carriers[0][0]
        quotes = unique(q for _, qs, _ in carriers for q in qs)
        fields[(path, key)] = StructuredField(path=path, local_key=key, quotes=quotes, feature_keys=refs)
    report.normalized = StructuredDraft(fields=list(fields.values()))
    return report

# 외부 호출 호환. 정규화 결과와 오류 문구 목록 반환
# 추출 초안의 값과 참조를 템플릿의 기존 계약에 맞게 정리한다.
def normalize_draft(template, base, draft, source, start, end):
    report = _normalize_report(template, base, draft, source, start, end)
    return report.normalized, report.issues

# 정규화한 초안을 기존 State의 복사본에 시험 적용하고 전체 상태 검사
# 초안을 임시 상태에 반영해 필드·인용·행·기능 참조의 유효성을 검사한다.
def source_quote_span(window, quote, slot=None, related_slots=()):
    q = quote.strip()
    if q:
        for current in (slot, *related_slots):
            if current is None or not 0 <= current.start < current.end <= len(window):
                continue
            if window[current.start:current.end] == q:
                return current.start, current.end
            # 원문 구간에 항목명이 포함될 수 있으므로 같은 문구의 첫 위치가 아닌 실제 필드 범위에서 찾는다.
            a = current.field.start
            b = current.field.end
            local = locate(window[a:b], q)
            if local is not None and window[a+local[0]:a+local[1]] == q:
                return a+local[0], a+local[1]
    return locate(window, q)


# 현재 필드와 연결된 파서 원문 항목을 찾는다.
def related_evidence_slots(marker, slots):
    # 기존 초안의 데이터 목적에 저장된 조건부 필수 문구도 원문 근거로 확인한다.
    if marker[0] == 'data_rules.fields.purpose':
        condition = slots.get(('data_rules.fields.required', marker[1]))
        if condition is not None and condition.reason == 'nonliteral_boolean':
            return (condition,)
    return ()


# 구조화 초안의 값·참조·원문 근거를 검사해 임시 상태를 만든다.
def inspect_candidate(template: Template, base: ProjectState, draft: StructuredDraft,
                      source: Source, start: int, end: int, *, parsed_slots=()):
    report = _normalize_report(template, base, draft, source, start, end)
    normalized = report.normalized
    state = base.model_copy(deep=True)
    result = TurnResult(state=state)
    window = source.text[start:end]
    slot_by_key = {(s.path, s.row_key): s for s in parsed_slots}
    row_ids = {}
    row_labels = {}
    raw_rows = {}
    for f in draft.fields:
        parent = f.path.rpartition('.')[0]
        if parent in template.rows and f.local_key is not None:
            raw_rows.setdefault((parent, f.local_key), []).append((f.path, f.local_key))
    for f in normalized.fields:
        parent, _, leaf = f.path.rpartition('.')
        if parent in template.rows and leaf == IDENTITIES[parent]:
            row_labels[(parent, f.local_key)] = f.value.strip()
    label_to_keys = {}
    for (parent, key), label in row_labels.items():
        label_to_keys.setdefault((parent, identity(label)), []).append(key)
    invalid_rows = set()
    for (parent, label), keys in label_to_keys.items():
        if len(keys) > 1:
            affected = [(parent, key) for key in keys]
            invalid_rows.update(affected)
            report.add(f'{parent}:duplicate_identity_across_rows:{label}',
                       [target for row in affected for target in raw_rows.get(row, [])])
    for (parent, key), members in raw_rows.items():
        if (parent, key) in row_labels:
            continue
        identity_key = (parent + '.' + IDENTITIES[parent], key)
        targets = [identity_key] if identity_key in members else [identity_key, *members]
        if any(f.path == identity_key[0] and f.local_key == key for f in draft.fields) or any(
                f.local_key == key and f.path.rpartition('.')[0] == parent for f in normalized.fields):
            report.add(f'{parent}@{key}:missing_identity_field', targets)
    for (parent, key), label in row_labels.items():
        if (parent, key) in invalid_rows:
            continue
        matches = [rid for rid, row in state.rows.items() if row.path == parent and identity(row.label) == identity(label)]
        if len(matches) > 1:
            report.add(f'{parent}:{key}:ambiguous_existing_row', raw_rows.get((parent, key), []))
            continue
        if matches:
            row_ids[(parent, key)] = matches[0]
        else:
            rid = f'R{state.next_row:04d}'
            while rid in state.rows:
                state.next_row += 1
                rid = f'R{state.next_row:04d}'
            state.rows[rid] = Row(path=parent, label=label)
            row_ids[(parent, key)] = rid
            state.next_row += 1
    ensure_public_ids(state)
    for f in normalized.fields:
        parent = f.path.rpartition('.')[0]
        marker = (f.path, f.local_key)
        rid = row_ids.get((parent, f.local_key)) if parent in template.rows else None
        if parent in template.rows and rid is None:
            continue
        value = f.value
        if f.path in FEATURE_LINK_PATHS:
            keys = normalized_feature_keys(f)
            ids = []
            unresolved = False
            for key in keys:
                feature_row = row_ids.get(('release_scope.features', key))
                if feature_row is not None:
                    ids.append(state.public_ids[feature_row])
                elif ('release_scope.features', key) in raw_rows:
                    unresolved = True
                elif key in base.public_ids.values() and key.startswith('FEAT-'):
                    ids.append(key)
                else:
                    report.add(f'{f.path}:unknown_feature_reference:{key}', [marker])
                    unresolved = True
            if unresolved or not ids:
                continue
            value = list(dict.fromkeys(ids))
        evidence = []
        for quote in f.quotes:
            left, right = source_quote_span(window, quote, slot_by_key.get(marker), related_evidence_slots(marker, slot_by_key))
            evidence.append(Evidence(source=source.name or '자연어 입력', digest=source.digest,
                                     start=start+left, end=start+right, quote=window[left:right]))
        target = Target(path=f.path, item=rid)
        previous = state.cells.get(target.key())
        if (previous and f.path == 'release_scope.supported_platforms'
                and isinstance(previous.value, list) and isinstance(value, list)
                and len(previous.value) == len(value) and set(previous.value) == set(value)):
            value = previous.value
        if previous and previous.value != value:
            if f.mode == 'append' and isinstance(previous.value, str) and isinstance(value, str):
                value = previous.value if value in previous.value else previous.value.rstrip() + '\n' + value
            elif f.mode == 'append' and isinstance(previous.value, list) and isinstance(value, list):
                value = list(dict.fromkeys([*previous.value, *value]))
            else:
                report.add(f'{target.key()}:conflicting_existing_value', [marker])
                continue
        if previous:
            if previous.value != value:
                previous.value = value
                result.saved += 1
            previous.evidence = list({(e.digest, e.start, e.end): e for e in [*previous.evidence, *evidence]}.values())
        else:
            state.cells[target.key()] = Cell(value=value, evidence=evidence)
            result.saved += 1
    if not report.problems:
        ensure_public_ids(state)
        try:
            validate_public_ids(state)
            validate_state(template, state)
        except ValueError as exc:
            report.add(f'state_validation:{exc}')
    if report.problems:
        result = TurnResult(state=base.model_copy(deep=True))
    return result, report

# 기존 호출부를 위해 후보 적용 결과와 오류 문구만 반환하는 간단한 래퍼 함수
# 검증 대상 초안에서 임시 프로젝트 상태와 검사 결과를 만든다.
def build_candidate(template: Template, base: ProjectState, draft: StructuredDraft,
                    source: Source, start: int, end: int) -> tuple[TurnResult, list[str]]:
    trial, report = inspect_candidate(template, base, draft, source, start, end)
    return trial, report.issues

# 구조 오류를 고칠 때 허용된 문제 필드만 교체·삭제하고 나머지는 보존
# 허용된 구조 오류 교정만 추출 초안에 적용한다.
def apply_structural_patch(draft, patch, allowed_targets):
    allowed = set(allowed_targets)
    touched = {(r.path, r.local_key) for r in patch.remove} | {(f.path, f.local_key) for f in patch.upsert}
    if not touched:
        raise ValueError('empty_structural_patch')
    if not touched <= allowed:
        raise ValueError('structural_repair_scope_violation:' + repr(sorted(touched-allowed, key=repr)))
    # 기존 필드의 remove+upsert는 하나의 교체로 정규화한다.
    # 없는 대상의 삭제, 빈 교체값, 충돌하는 upsert는 기존 검사에서 거부한다.
    patch = canonical_semantic_patch(draft, patch)
    representatives = {}
    for f in draft.fields:
        representatives.setdefault((f.path, f.local_key), f)
    replacement = apply_patch(StructuredDraft(fields=list(representatives.values())), patch)
    replacements = {(f.path, f.local_key): f for f in replacement.fields if (f.path, f.local_key) in touched}
    out = []
    emitted = set()
    for f in draft.fields:
        marker = (f.path, f.local_key)
        if marker not in touched:
            out.append(f.model_copy(deep=True))
        elif marker in replacements and marker not in emitted:
            out.append(replacements[marker])
            emitted.add(marker)
    out.extend(f for marker, f in replacements.items() if marker not in emitted)
    return StructuredDraft(fields=out)

# 필드 배열의 순서가 달라져도 동일한 구조 오류와 초안을 식별한다.
# 초안의 구조를 일관된 비교 키로 나타낸다.
def structural_draft_signature(draft: StructuredDraft) -> tuple[str, ...]:
    import json
    return tuple(sorted(json.dumps(f.model_dump(mode='json'), sort_keys=True, ensure_ascii=False)
                        for f in draft.fields))

# 유형별 구조 오류 수를 계산해 교정 진행 여부를 확인한다.
def structural_problem_counts(report: DraftInspection):
    from collections import Counter
    return Counter((re.sub(r'^field\[\d+\]:', '', p.message), tuple(sorted(p.targets, key=repr)))
                   for p in report.problems)

# 오류 대상마다 실제 원문에 없는 인용의 수를 계산한다. 인용을 임의로 수정하지 않는다.
# 직접 원문과 일치하지 않는 구조 교정 인용 수를 계산한다.
def invalid_structural_quote_count(draft, source, start, end):
    window = source.text[start:end]
    from core.planning_logic import review_segments
    segments = review_segments(window)
    cache = {q: resolve_initial_quote(window, q, segments)
             for q in {q for f in draft.fields for q in f.quotes}}
    return sum(cache[q] is None for f in draft.fields for q in set(f.quotes))

# 잘못된 인용의 유사 원문 구절을 읽기 전용 힌트로 제공한다.
# 유사도는 후보 검색에만 사용하고, 근거 검증이나 자동 채택에는 사용하지 않는다.
# 잘못된 인용을 복구할 수 있도록 실제 원문 위치를 제시한다.
def structural_quote_hints(draft, targets, window):
    from difflib import get_close_matches
    from core.planning_logic import review_segments
    segments = review_segments(window)
    # 긴 문서에서도 불필요하게 큰 비교/요청이 발생하지 않도록 후보 길이와 개수를 제한한다.
    searchable = list(dict.fromkeys(segment for segment in segments if len(segment) <= 600))
    hints = []
    candidate_cache = {}
    for field in draft.fields:
        if (field.path, field.local_key) not in targets:
            continue
        for quote in dict.fromkeys(field.quotes):
            if not quote.strip() or resolve_initial_quote(window, quote, segments) is not None:
                continue
            if quote not in candidate_cache:
                matches = get_close_matches(quote.strip(), searchable, n=3, cutoff=0.65) if len(quote) <= 600 else []
                candidate_cache[quote] = [q for q in matches if locate(window, q) is not None]
            candidates = candidate_cache[quote]
            hints.append({'path': field.path, 'key': field.local_key,
                          'invalid_quote': quote, 'source_candidates': candidates})
    return hints

# 구조 교정안을 복사본에 적용한 뒤 실제 오류 해결 여부를 확인한다.
# 정상 필드의 수정 제한과 기존 State의 원자성은 기존 검증을 그대로 사용한다.
# 구조 교정이 허용 범위를 지키며 기존 정상값을 보존하는지 검사한다.
def inspect_structural_repair(template, base, draft, patch, report, source, start, end, *, seen=()):
    try:
        updated = apply_structural_patch(draft, patch, report.targets)
    except ValueError as exc:
        return None, None, [f'invalid_structural_patch:{exc}']
    signature = structural_draft_signature(updated)
    if signature == structural_draft_signature(draft):
        return None, None, ['structural_repair_no_effect', *report.issues]
    if signature in seen:
        return None, None, ['structural_repair_cycle', *report.issues]
    _, updated_report = inspect_candidate(template, base, updated, source, start, end)
    if updated_report.problems:
        if not updated_report.targets or any(not p.targets for p in updated_report.problems):
            return None, None, ['structural_repair_unrecoverable', *updated_report.issues]
        before = structural_problem_counts(report)
        after = structural_problem_counts(updated_report)
        # 같은 오류에서 잘못된 인용이 여러 개라면 일부 인용의 복구도 실제 진척이다.
        fewer_bad_quotes = (not (after - before) and
                            invalid_structural_quote_count(updated, source, start, end) <
                            invalid_structural_quote_count(draft, source, start, end))
        if not (before - after) and not fewer_bad_quotes:
            return None, None, ['structural_repair_no_progress', *updated_report.issues]
    return updated, updated_report, []
