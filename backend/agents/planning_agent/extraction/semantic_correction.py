# 검토 근거로 교정 가능 범위를 계산하고 인용·변경 권한·기존 값 보존을 검사한다.

from __future__ import annotations
import re
from collections import defaultdict, deque
from dataclasses import dataclass
from core.planning_logic import locate
from core.planning_schema import FEATURE_LINK_PATHS, IDENTITIES, SYSTEM_OWNED_PATHS
from extraction.semantic_references import (
    literal,
    quote_indices,
    semantic_row_alias,
    candidate_rows,
)
from extraction.structured_contracts import (
    StructuredPatch,
    StructuredPatchTarget,
    StructuredVerdict,
    issue_id,
    issue_locations,
    issue_records,
    unique_issues,
)
from extraction.structured_candidate import apply_patch, inspect_candidate, normalized_feature_keys


# 검토자가 지정한 정확한 필드/행/작업만 허용. 잘못된 대상은 전체 검토를 실패시키지 않고 제외한다.
# 검토된 의미 오류가 허용하는 교정 대상과 종류를 계산한다.
def semantic_permissions(verdict, template, segment_count, *, draft=None, existing_state=None):
    allowed = set()
    warnings = []
    for issue in verdict.issues:
        if any(i < 0 or i >= segment_count for i in issue.source_indices):
            warnings.append('원문 구간 번호가 잘못되어 자동 복구하지 못했어: ' + issue.description)
            continue
        for target in issue.targets:
            path, key = target.path, target.local_key
            # 누락된 신규 반복 행은 템플릿의 실제 세부 필드로만 권한을 펼친다.
            if path in template.rows:
                existing_keys = {f.local_key for f in draft.fields
                                 if f.local_key and f.path.rpartition('.')[0] == path} if draft is not None else set()
                if draft is not None:
                    existing_keys.update(f.value for f in draft.fields
                        if f.path == path + '.' + IDENTITIES[path] and isinstance(f.value, str))
                if existing_state is not None:
                    existing_keys.update(label for rid, row in existing_state.rows.items()
                                         if row.path == path for label in (rid, row.label))
                if (draft is None or issue.kind != 'missing' or target.action != 'upsert'
                        or not issue.source_indices or not key or not key.strip()
                        or any(semantic_row_alias(key) == semantic_row_alias(label) for label in existing_keys)):
                    warnings.append('신규 행 추가로 확인되지 않는 교정 경로: ' + path)
                    continue
                allowed.update((field, key, 'upsert') for field in template.fields
                               if field.rpartition('.')[0] == path and field not in SYSTEM_OWNED_PATHS)
                continue
            if path not in template.fields or path in SYSTEM_OWNED_PATHS:
                warnings.append('허용되지 않는 교정 경로: ' + path)
                continue
            if path.rpartition('.')[0] in template.rows:
                if not key or not key.strip():
                    warnings.append('교정 대상 행이 불명확해: ' + path)
                    continue
            else:
                key = None  # 단일 필드에 불필요하게 붙은 행 키는 의미 변경 없이 정리한다.
            allowed.add((path, key, target.action))
    # 서로 다른 검토 항목이 동일 필드에 삭제와 수정을 요구하면 자동 선택하지 않는다.
    conflicts = {(path, key) for path, key, action in allowed
                 if (path, key, 'remove' if action == 'upsert' else 'upsert') in allowed}
    if conflicts:
        warnings.extend('교정 작업 충돌: ' + str(target) for target in sorted(conflicts, key=repr))
        allowed = {entry for entry in allowed if entry[:2] not in conflicts}
    return allowed, warnings

# 의미 오류 하나가 허용하는 정확한 수정 대상을 계산한다.
def _issue_permissions(issue, template, segment_count, *, draft=None, existing_state=None):
    # 단일 오류의 권한 계산도 전체 권한 계산과 같은 검증기를 거친다.
    # 문맥 없는 호출은 명시적 leaf 권한만, 문맥 있는 호출은 기존 신규 행 규칙도 적용한다.
    rights, _ = semantic_permissions(StructuredVerdict(valid=False, issues=[issue]),
                                     template, segment_count, draft=draft, existing_state=existing_state)
    return rights


# 의미 교정에서 허용되지 않은 경로·행·작업만 제외한다. 권한 범위 자체는 확대하지 않는다.
# 의미 검토에서 허용한 변경에 해당하는 교정만 분리한다.
def filter_semantic_patch(patch, allowed):
    ignored = {(r.path, r.local_key, 'remove') for r in patch.remove
               if (r.path, r.local_key, 'remove') not in allowed}
    ignored.update((f.path, f.local_key, 'upsert') for f in patch.upsert
                   if (f.path, f.local_key, 'upsert') not in allowed)
    return StructuredPatch(
        remove=[r.model_copy(deep=True) for r in patch.remove
                if (r.path, r.local_key, 'remove') in allowed],
        upsert=[f.model_copy(deep=True) for f in patch.upsert
                if (f.path, f.local_key, 'upsert') in allowed],
    ), sorted(ignored, key=repr)

# 의미 검토가 잘못된 메타데이터의 수정을 허용한 경우에만 null을 명시적 삭제로 바꾼다.
# 원문에 있는 동작/식별자/기능 연결이나 출시 여부는 자동 삭제 대상으로 확대하지 않는다.
NULL_CLEAR_FIELDS = frozenset({'data_rules.fields.required', 'data_rules.fields.source'})

# 검토 근거로 비울 수 있는 실제 대상만 수집한다.
def semantic_clear_targets(draft, allowed, verdict, template, segment_count):
    from core.planning_logic import review_segments
    records = {(f.path, f.local_key): f for f in draft.fields}
    clearable, protected = set(), set()
    storage = records.get(('data_rules.storage_and_management', None))
    storage_parts = set(review_segments(storage.value)) if storage and isinstance(storage.value, str) else set()
    for issue in verdict.issues:
        permissions = _issue_permissions(issue, template, segment_count)
        for p, k, a in permissions:
            old = records.get((p, k))
            # 분류 오류인 형식 필드는 동일한 내용이 보관 정책에 이미 존재할 때만 제거한다.
            duplicate_storage = (p == 'data_rules.fields.format_and_structure' and issue.kind == 'classification'
                and old is not None and storage_parts and isinstance(old.value, str)
                and bool(old.value.strip()) and old.value.strip() in storage.value
                and set(review_segments(old.value)) <= storage_parts
                and bool(old.quotes) and set(old.quotes) <= set(storage.quotes))
            # 근거 없는 우선순위만 선택적 삭제로 변환한다. 목록은 단일 잘못된 원소일 때만 허용한다.
            unsupported_feature_metadata = (issue.kind == 'unsupported' and old is not None and (
                p == 'release_scope.features.priority' or
                (p == 'release_scope.features.done_criteria' and isinstance(old.value, list) and len(old.value) == 1)))
            if (p in NULL_CLEAR_FIELDS and issue.kind in ('unsupported', 'distorted')) or duplicate_storage or unsupported_feature_metadata:
                clearable.add((p, k))
            else:
                protected.add((p, k))
    return {target for target in clearable - protected if target in records and target[1]
            and ((*target, 'upsert') in allowed or (*target, 'remove') in allowed)}

# 교정의 빈 값 표현을 기존 저장 계약에 맞게 정리한다.
def normalize_semantic_nulls(draft, patch, allowed, verdict, template, segment_count):
    clearable = semantic_clear_targets(draft, allowed, verdict, template, segment_count)
    if any(f.path == 'data_rules.storage_and_management' for f in [*patch.upsert, *patch.remove]):
        clearable = {target for target in clearable if target[0] != 'data_rules.fields.format_and_structure'}
    removals = {(r.path, r.local_key) for r in patch.remove}
    converted, updates = set(), []
    for item in patch.upsert:
        target = (item.path, item.local_key)
        # 동일 필드의 복수 업데이트나 삭제 충돌은 기존 검증에 맡긴다.
        if (item.path in template.fields
                and item.local_key and target in clearable
                and (*target, 'upsert') in allowed and target not in removals
                and item.value is None and item.mode == 'set' and not item.feature_keys
                and sum((f.path, f.local_key) == target for f in patch.upsert) == 1):
            converted.add(target)
        else:
            updates.append(item.model_copy(deep=True))
    normalized = StructuredPatch(remove=[*patch.remove, *(StructuredPatchTarget(path=p, local_key=k)
                                 for p, k in sorted(converted, key=repr))], upsert=updates)
    # 검토 권한이 확인된 null 변환만 삭제 작업으로 처리한다.
    effective = allowed | {(*target, 'remove') for target in converted}
    return normalized, effective, converted

# 잘못 반복된 마지막 경로는 정확한 기존 대상 및 삭제 권한이 있을 때만 정리한다.
# 교정 삭제 대상을 실제 행·필드 경로로 정규화한다.
def normalize_semantic_removal_paths(patch, draft, allowed, template):
    existing = {(f.path, f.local_key) for f in draft.fields}
    result = patch.model_copy(deep=True)
    for item in result.remove:
        if item.path in template.fields:
            continue
        parent, _, leaf = item.path.rpartition('.')
        if (parent in template.fields and parent.rpartition('.')[2] == leaf
                and (parent, item.local_key) in existing
                and (parent, item.local_key, 'remove') in allowed):
            item.path = parent
    return result

# 부모 행만 허용된 경우 신원을 식별하는 필드와 핵심 동작/목적만 기본 권한으로 부여한다.
# 나머지 하위 속성은 실제 오류의 정확한 leaf와 근거가 있어야 한다.
IMPLICIT_ROW_FIELDS = {
    'goals.metrics': {'name', 'current_value', 'target_value'},
    'release_scope.features': {'name', 'behavior_and_value'},
    'release_scope.tech_stack': {'area', 'choice'},
    'user_experience.screens': {'screen_or_step'},
    'policies.exceptions': {'condition', 'system_response'},
    'data_rules.fields': {'name', 'purpose'},
    'release_plan.milestones': {'stage', 'schedule'},
    'release_plan.glossary_and_references': {'name', 'definition'},
}

SENSITIVE_UPSERTS = frozenset({
    'release_scope.features.priority', 'release_scope.features.included_in_release', 'release_scope.features.done_criteria',
    'release_scope.tech_stack.reason', 'data_rules.fields.source', 'data_rules.fields.required',
    'data_rules.fields.format_and_structure', 'user_experience.screens.next_screen',
    'release_plan.milestones.owner', 'release_plan.milestones.completion_criteria',
    *FEATURE_LINK_PATHS,
})

# 교정 권한을 요청된 실제 대상 범위 안으로 제한한다.
def restrict_permissions(verdict, template, segment_count, draft, state, allowed):
    # 신규 행의 기본 슬롯과 명시적 leaf 권한을 구분한다. 상충하는 권한은 기존 함수가 이미 차단했다.
    explicit, _ = semantic_permissions(verdict, template, segment_count)
    permitted = set()
    for path, key, action in allowed:
        parent, _, leaf = path.rpartition('.')
        if (path, key, action) in explicit or leaf in IMPLICIT_ROW_FIELDS.get(parent, {IDENTITIES.get(parent)}):
            permitted.add((path, key, action))
    # 누락/연결 추가 판단만으로 기존 값을 삭제하지 못하게 한다.
    deletion_rights = set()
    for issue in verdict.issues:
        if issue.kind in ('unsupported', 'distorted', 'classification', 'regression'):
            rights = _issue_permissions(issue, template, segment_count)
            deletion_rights.update(t for t in rights if t[2] == 'remove')
    return {t for t in permitted if t[2] != 'remove' or t in deletion_rights}

# 교정 근거에 명시된 원문 번호를 수집한다.
def explicit_source_indices(verdict, target, template, segment_count):
    refs = set()
    for issue in verdict.issues:
        if not issue.source_indices or any(not 0 <= i < segment_count for i in issue.source_indices):
            continue
        exact = _issue_permissions(issue, template, segment_count)
        if target in exact:
            refs.update(issue.source_indices)
    return refs

# 민감한 교정 대상에 직접 원문 근거가 누락됐는지 검사한다.
def ungrounded_sensitive_targets(patch, verdict, template, segments):
    bad = set()
    for f in patch.upsert:
        # 삭제를 위한 null은 별도 명시적 삭제 계약에서 검사한다.
        if f.path not in SENSITIVE_UPSERTS or (f.value is None and not f.feature_keys):
            continue
        target = (f.path, f.local_key, 'upsert')
        permitted = explicit_source_indices(verdict, target, template, len(segments))
        matched = permitted.intersection(quote_indices(f.quotes, segments))
        if not matched:
            bad.add((f.path, f.local_key))
        elif f.path == 'release_scope.features.priority' and isinstance(f.value, str) and re.fullmatch(r'P[0-9]+', f.value.strip(), re.I):
            token = re.compile(r'(?<![A-Za-z0-9])' + re.escape(f.value.strip()) + r'(?![A-Za-z0-9])', re.I)
            if not any(token.search(segments[i]) for i in matched) or not any(token.search(q) for q in f.quotes):
                bad.add((f.path, f.local_key))
    return bad

# 누락 보완을 이유로 기존 단일 값을 덮어쓰는 교정을 검사한다.
def missing_scalar_overwrites(draft, patch, verdict, template, segment_count):
    from extraction.response_normalization import MULTILINE_TEXT_FIELDS
    old = {(f.path, f.local_key): f for f in draft.fields}
    additions, corrections = set(), set()
    for issue in verdict.issues:
        rights = _issue_permissions(issue, template, segment_count)
        (additions if issue.kind == 'missing' else corrections).update(rights)
    return {(f.path,f.local_key) for f in patch.upsert
            if (f.path,f.local_key,'upsert') in additions - corrections
            and (f.path,f.local_key) in old and f.path not in FEATURE_LINK_PATHS
            and template.fields.get(f.path) != 'list' and f.path not in MULTILINE_TEXT_FIELDS
            and old[(f.path,f.local_key)].value != f.value}

# 신규 기본 필드까지 검토자가 지정한 근거 후보를 전달한다. 임의 확대 금지.
def issue_source_candidates(verdict, target, template, segment_count):
    explicit = explicit_source_indices(verdict, target, template, segment_count)
    if explicit:
        return explicit
    path, key, action = target
    parent, _, leaf = path.rpartition('.')
    if action != 'upsert' or parent not in template.rows or leaf not in IMPLICIT_ROW_FIELDS.get(parent, set()):
        return set()
    sets = {tuple(sorted(set(i.source_indices))) for i in verdict.issues
            if i.kind == 'missing' and i.source_indices and all(0 <= n < segment_count for n in i.source_indices)
            and any(t.path == parent and t.local_key == key and t.action == 'upsert' for t in i.targets)}
    # 명시적으로 고른 인용은 허용하되 자동 임시 인용은 아래에서 유일한 근거만 사용한다.
    return set().union(*sets) if sets else set()

# 인용 누락 신규 기본 슬롯에만 검토 근거를 임시 연결. 의미 재검토를 반드시 거친다. 잘못 쓴 인용, 기존 값, 민감 속성, 복수의 상충하는 근거 후보는 고치지 않는다.
def inherit_new_row_evidence(draft, patch, verdict, template, segments, allowed):
    from extraction.structured_contracts import StructuredPatch
    old = {(f.path, f.local_key) for f in draft.fields}
    new = {(f.path, f.local_key): f for f in patch.upsert}
    updates, filled = [], []
    for f in patch.upsert:
        p, key = f.path, f.local_key
        parent, _, leaf = p.rpartition('.')
        identity_target = (parent + '.' + IDENTITIES.get(parent, ''), key)
        target = (p, key, 'upsert')
        if (target in allowed and key and parent in template.rows and (p, key) not in old
                and identity_target not in old and identity_target in new and f.mode == 'set'
                and not f.quotes and not f.feature_keys and isinstance(f.value, str) and f.value.strip()
                and leaf in IMPLICIT_ROW_FIELDS.get(parent, set()) and p not in SENSITIVE_UPSERTS):
            # 같은 슬롯에 대한 서로 다른 검토 근거를 임의 합치지 않는다.
            candidates = {tuple(sorted(set(i.source_indices))) for i in verdict.issues
                          if i.kind in ('missing', 'classification') and i.source_indices
                          and all(0 <= n < len(segments) for n in i.source_indices)
                          and any(t.local_key == key and t.action == 'upsert' and t.path in (p, parent)
                                  for t in i.targets)}
            if len(candidates) == 1:
                refs = next(iter(candidates))
                name = new[identity_target].value
                # 임의 행 키를 쓰는 정상 응답은 직접 인용하면 된다. 검토자가 지정한 이름과
                # 실제 신규 행의 이름이 다른 경우 자동 근거 승계로 숨기지 않는다.
                if not isinstance(name, str) or not (literal(name) == literal(key)
                        or any(locate(segments[n], name.strip()) is not None for n in refs)):
                    updates.append(f)
                    continue
                f = f.model_copy(update={'quotes': [segments[n] for n in refs]}, deep=True)
                filled.append({'path': p, 'local_key': key, 'source_indices': list(refs), 'provisional': True})
        updates.append(f)
    return StructuredPatch(remove=patch.remove, upsert=updates), filled

# 오류의 확정 심각도가 아니라 자동 교정 검증 우선순위다. 낮아도 무시하지 않는다.
def issue_risk(issue):
    paths = {t.path for t in issue.targets}
    if (any(t.action == 'remove' for t in issue.targets)
            or paths.intersection({'policies.eligibility_and_permissions', 'policies.behavior_and_state_changes',
                                   'data_rules.storage_and_management', 'data_rules.error_and_integrity_handling',
                                   'data_rules.input_validation'})):
        return 'high'
    if paths.intersection(SENSITIVE_UPSERTS) or issue.kind in ('distorted', 'unsupported', 'regression'):
        return 'high'
    return 'standard' if issue.targets else 'uncertain'

# 모든 추가/변경의 인용이 검토자가 부여한 근거 범위와 연결되어야 한다. 근거 없는 기존 주장 제거는 별도의 삭제 계약과 의미 재검토가 담당한다.
# 삭제할 사실이 다른 필드에 그대로 남고 원문 근거와 분류 권한을 확인할 수 있을 때만 중복 목록 항목 제거를 허용한다.
def _grounded_redundant_list_removal(field, patch, verdict, template, segments, draft):
    if (draft is None or field.path in SENSITIVE_UPSERTS or
            template.fields.get(field.path) != 'list' or field.mode != 'set' or
            field.feature_keys or not isinstance(field.value, list) or not field.value):
        return False
    target = (field.path, field.local_key, 'upsert')
    previous = [f for f in draft.fields if (f.path, f.local_key) == target[:2]]
    if len(previous) != 1:
        return False
    old = previous[0]
    if (old.mode != 'set' or old.feature_keys or not isinstance(old.value, list) or
            not all(isinstance(v, str) and v.strip() for v in [*old.value, *field.value]) or
            len(set(old.value)) != len(old.value) or len(set(field.value)) != len(field.value) or
            len(field.value) >= len(old.value) or
            [v for v in old.value if v in field.value] != field.value):
        return False
    # 남기는 모든 값의 기존 근거를 정확히 보존한다. 새 인용이나 뜻이 비슷한 문구로 바꾸지 않는다.
    if (not field.quotes or not set(field.quotes).issubset(old.quotes) or
            any(not quote_indices([q], segments) for q in field.quotes) or
            any(not any(locate(q, v) is not None for q in field.quotes) for v in field.value) or
            any(not any(locate(q, v) is not None for v in field.value) for q in field.quotes)):
        return False
    relevant = [i for i in verdict.issues if target in semantic_permissions(
        StructuredVerdict(valid=False, issues=[i]), template, len(segments))[0]]
    if not relevant or any(i.kind != 'classification' for i in relevant):
        return False
    refs = {n for i in relevant for n in i.source_indices if 0 <= n < len(segments)}
    from core.planning_logic import review_segments
    touched = {(f.path, f.local_key) for f in [*patch.upsert, *patch.remove]}
    # 행 삭제가 하위 필드에 간접 영향을 줄 수 있으므로 해당 행도 제외한다.
    removed_rows = {(f.path, f.local_key) for f in patch.remove if f.path in template.rows}
    for value in (v for v in old.value if v not in field.value):
        evidence = {n for q in old.quotes if locate(q, value) is not None
                    for n in quote_indices([q], segments) if n in refs and locate(segments[n], value) is not None}
        if not evidence:
            return False
        if not any(
            (f.path, f.local_key) not in touched and
            (f.path.rpartition('.')[0], f.local_key) not in removed_rows and
            f.path != field.path and not f.feature_keys and
            ((isinstance(f.value, str) and value in review_segments(f.value)) or
             (isinstance(f.value, list) and value in f.value)) and
            any(evidence.intersection(quote_indices([q], segments)) for q in f.quotes
                if locate(q, value) is not None)
            for f in draft.fields
        ):
            return False
    return True


# 원문 근거가 부족한 교정 대상을 찾는다.
def ungrounded_patch_targets(patch, verdict, template, segments, *, draft=None):
    from extraction.semantic_references import quote_indices
    bad = set()
    for f in patch.upsert:
        if f.value is None and not f.feature_keys:
            continue
        target = (f.path, f.local_key, 'upsert')
        refs = issue_source_candidates(verdict, target, template, len(segments))
        if not refs or not refs.intersection(quote_indices(f.quotes, segments)):
            if not _grounded_redundant_list_removal(f, patch, verdict, template, segments, draft):
                bad.add((f.path, f.local_key))
    return bad


# 검토 결과에서 계산한 허용 변경 대상과 보존 조건을 읽기 전용으로 보관한다.
@dataclass(frozen=True)
class CorrectionPlan:
    original_allowed: frozenset[tuple[str, str | None, str]]
    allowed: frozenset[tuple[str, str | None, str]]
    new_row_scopes: frozenset[tuple[str, str | None]]
    clear_targets: frozenset[tuple[str, str | None]]
    warnings: tuple[str, ...]


# 예정된 수정과 실제 수정에 같은 변경 의존성 검사를 적용한다.
def _atomic_deferred_targets(draft, touched, removed, safe_clears, verdict, template, segment_count, bad, *, independent_appends=frozenset()):
    groups = []
    existing = {(f.path, f.local_key) for f in draft.fields}
    for parent, key in {(p.rpartition('.')[0], k) for p, k in touched
                        if p.rpartition('.')[0] in template.rows}:
        members = {(p, k) for p, k in touched if p.rpartition('.')[0] == parent and k == key}
        identity_target = (parent + '.' + IDENTITIES[parent], key)
        if identity_target not in existing or identity_target in members or members & (removed - safe_clears):
            groups.append(members)
    # 삭제와 재분류/교체가 함께 있는 교정은 서로 분리하지 않는다.
    for issue in verdict.issues:
        permissions = _issue_permissions(issue, template, segment_count, draft=draft)
        members = {entry[:2] for entry in permissions} & touched
        if not members or members <= safe_clears:
            continue
        if issue.kind in ('classification', 'distorted', 'unsupported') or members & removed:
            # 기존 완료 기준에 추가한 목록만 분리한다. 이동·삭제·교체와 여러 필드의 분류 변경은 함께 처리하며 분리 후보는 독립 검토한다.
            if not (members <= independent_appends and not members & removed):
                groups.append(members)
        else:
            # 같은 오류가 지정한 동일 기존 행의 복수 필드는 독립이라고 추정하지 않는다.
            for parent, key in {(p.rpartition('.')[0], k) for p, k in members if k is not None}:
                groups.append({(p, k) for p, k in members if p.rpartition('.')[0] == parent and k == key})
    # 독립 삭제는 기존 검증을 통과할 때만 유지한다. 같은 행/교정 항목은 함께 보류한다.
    while True:
        expanded = bad | set().union(*(g for g in groups if g & bad))
        if expanded == bad:
            break
        bad = expanded
    return bad


# 독립 검토 결과에서 허용 대상·근거·보존 조건을 갖춘 교정 계획을 구성한다.
def build_correction_plan(verdict, template, segment_count, draft, state, *, scoped):
    allowed, warnings = semantic_permissions(verdict, template, segment_count,
                                             draft=draft, existing_state=state)
    if scoped:
        allowed = restrict_permissions(verdict, template, segment_count, draft, state, allowed)
    original_allowed = frozenset(allowed)
    clear_targets = semantic_clear_targets(draft, allowed, verdict, template, segment_count) if allowed else set()
    if scoped:
        # 근거가 필요한 민감 필드는 원문 범위를 명시해야 교체할 수 있다. 널로 비우는 계약과 명시적 삭제는 별도로 판단한다.
        existing = {(f.path, f.local_key) for f in draft.fields
                    if f.feature_keys or f.value not in (None, '', [])}
        blocked = {t[:2] for t in allowed if t[2] == 'upsert' and t[0] in SENSITIVE_UPSERTS
                   and t[:2] in existing - clear_targets
                   and not explicit_source_indices(verdict, t, template, segment_count)}
        if blocked:
            touched = {t[:2] for t in allowed}
            removed = {t[:2] for t in allowed if t[2] == 'remove'}
            safe_clears = clear_targets & removed
            if ('data_rules.storage_and_management', None) in touched:
                safe_clears = {t for t in safe_clears if t[0] != 'data_rules.fields.format_and_structure'}
            deferred = _atomic_deferred_targets(draft, touched, removed, safe_clears,
                                                verdict, template, segment_count, blocked)
            allowed = {t for t in allowed if t[:2] not in deferred}
            clear_targets -= deferred
            warnings.extend('원문 근거 또는 연결 교정 근거 확인 보류: ' + str(t)
                            for t in sorted(deferred, key=repr))
    explicit, _ = semantic_permissions(verdict, template, segment_count)
    new_row_scopes = {(path.rpartition('.')[0], key) for path, key, action in allowed - explicit
                      if path.rpartition('.')[0] in template.rows and action == 'upsert'}
    return CorrectionPlan(original_allowed, frozenset(allowed | {(*t, 'remove') for t in clear_targets}),
                          frozenset(new_row_scopes), frozenset(clear_targets), tuple(warnings))


# 누락만 지적된 기존 서술/목록은 교체하지 않고 보완한다. 구조 교정의 동작은 바꾸지 않는다.
# 허용되지 않은 값 삭제나 정상 내용 손실을 방지한다.
def preserve_missing_values(draft, patch, verdict, template, segment_count, *, deduplicate_complete_sentences=False,
                            allow_reviewed_source_restatement=False):
    from extraction.response_normalization import MULTILINE_TEXT_FIELDS, normalize_initial_value, unique
    additions, corrections = set(), set()
    classification_targets, nonadditive_targets = set(), set()
    link_additions, link_corrections = set(), set()
    for issue in verdict.issues:
        targets = _issue_permissions(issue, template, segment_count)
        (additions if issue.kind == 'missing' else corrections).update(targets)
        if issue.kind == 'classification':classification_targets.update(targets)
        elif issue.kind != 'missing':nonadditive_targets.update(targets)
        # 관계 누락은 추가로 취급하고, 잘못된 기존 관계는 별도 오류 유형으로 교체한다.
        (link_additions if issue.kind in ('missing', 'relation') else link_corrections).update(targets)
    records = {(f.path, f.local_key): f for f in draft.fields}
    updates = []
    for raw in patch.upsert:
        item = raw.model_copy(deep=True)
        old = records.get((item.path, item.local_key))
        kind = template.fields.get(item.path)
        if (old is not None and item.path in FEATURE_LINK_PATHS
                and (item.path, item.local_key, 'upsert') in link_additions - link_corrections
                and (item.path, item.local_key, 'remove') not in link_additions | link_corrections
                and item.quotes and old.quotes and item.mode == old.mode == 'set'):
            # 신규 근거와 정상 형식이 있는 연결만 병합한다. 잘못된 참조는 이후 구조 검사에서 거부한다.
            old_refs, new_refs = normalized_feature_keys(old), normalized_feature_keys(item)
            if old_refs and new_refs:
                item.value = None
                item.feature_keys = unique([*old_refs, *new_refs])
                item.quotes = unique([*old.quotes, *item.quotes])
        
        
        
        
        
        
        target=(item.path,item.local_key,'upsert')
        conflicting=target in nonadditive_targets
        explicit_completion_append=(item.path=='release_scope.features.done_criteria'
            and item.mode=='append' and target in classification_targets and not conflicting
            and (item.path,item.local_key,'remove') not in additions | corrections)
        if (old is not None and (target in additions - corrections or explicit_completion_append)
                and item.path not in FEATURE_LINK_PATHS
                and (kind == 'list' or item.path in MULTILINE_TEXT_FIELDS)
                and item.quotes and not item.feature_keys and not old.feature_keys):
            value, _, error = normalize_initial_value(item.path, kind, item.value)
            if not error and isinstance(old.value, str) and isinstance(value, str) and value.strip():
                # 정확히 동일한 문장 경계의 기존 접미부/추가 접두부만 중복 제거한다.
                # 뜻이 비슷하거나 조건 일부가 달라진 문장을 임의 삭제하지 않는다.
                from core.planning_logic import review_segments
                previous_parts, added_parts = review_segments(old.value), review_segments(value)
                overlap = next((n for n in range(min(len(previous_parts),len(added_parts)),0,-1)
                    if previous_parts[-n:] == added_parts[:n]
                    and all(part.endswith(('.', '!', '?', '。', '！', '？')) for part in added_parts[:n])), 0)
                if value == old.value or value in old.value.splitlines():
                    item.value = old.value
                elif value.startswith(old.value + '\n') or value.startswith(old.value + ' '):
                    item.value = value
                elif (allow_reviewed_source_restatement
                        and item.path == 'data_rules.fields.source'
                        and item.mode == old.mode == 'set'
                        and len(previous_parts) == len(added_parts) == 1
                        and len(old.value.splitlines()) == len(value.splitlines()) == 1
                        and old.quotes and set(old.quotes) < set(item.quotes)
                        and not re.search(r'\d', old.value)
                        and re.findall(r'\w+', old.value)
                        and all(word in value for word in re.findall(r'\w+', old.value))):
                    # 기존/신규 인용과 기존 어휘가 모두 남아 있는 단일 출처의 재서술만
                    # 임시 교정 후보로 허용한다. 어휘 포함은 의미 승인 근거가 아니다.
                    # 독립 변경 검토와 최종 전체 검토를 통과해야 저장된다.
                    item.value = value
                elif overlap:
                    extra = added_parts[overlap:]
                    item.value = old.value + ('\n' + '\n'.join(extra) if extra else '')
                elif deduplicate_complete_sentences and added_parts and all(
                        part.endswith(('.', '!', '?', '。', '！', '？')) for part in added_parts):
                    # 이미 보존된 완전한 문장만 추가분에서 제거한다. 기존 문장은 그대로 유지한다.
                    extra = [part for part in added_parts if part not in previous_parts]
                    item.value = old.value + ('\n' + '\n'.join(extra) if extra else '')
                else:
                    item.value = old.value + '\n' + value
            elif not error and isinstance(old.value, list) and isinstance(value, list) and value:
                item.value = unique([*old.value, *value])
            else:
                updates.append(item)
                continue
            # 새 인용이 없는 경우는 위에서 병합하지 않아 기존 근거 검증이 그대로 작동한다.
            item.quotes = unique([*old.quotes, *item.quotes])
            # mode는 이전 원문 구간의 State에 적용하는 방식이므로 기존 모드를 보존한다.
            item.mode = old.mode
        updates.append(item)
    return StructuredPatch(remove=patch.remove, upsert=updates)

# 구조 검사와 동일한 apply_patch를 재사용하고 허용된 작업 밖의 변경은 차단한다.
# 교정 후보의 권한·근거·구조·보존 조건을 검사한다.
# 수정 범위를 검사한 뒤 변경을 한 번 적용하고 해당 후보를 반환한다.
def checked_semantic_draft(draft, patch, allowed):
    touched = {(r.path, r.local_key, 'remove') for r in patch.remove} | {
        (f.path, f.local_key, 'upsert') for f in patch.upsert}
    if not touched:
        return None, ['semantic_repair_no_effect']
    if unexpected := touched - allowed:
        return None, ['semantic_repair_scope_violation:' + repr(sorted(unexpected, key=repr))]
    try:
        updated = apply_patch(draft, patch)
    except ValueError as exc:
        return None, [f'invalid_patch:{exc}']
    if updated == draft:
        return None, ['semantic_repair_no_effect']
    return updated, []


# 모델 교정안의 범위와 권한을 검사한다.
def inspect_semantic_patch(draft, patch, allowed):
    # 진단만 필요한 기존 호출자와의 호환을 유지한다.
    return checked_semantic_draft(draft, patch, allowed)[1]

# 전체 후보에서 구조 오류가 발견된 경우에만, 오류가 있는 변경 묶음을 보류한다.
# 신규 행/기존 행의 정체성과 의존 삭제가 관련된 교정은 중간 상태로 분리하지 않는다.
# 잘못된 교정 부분만 독립 검토로 복구하고 정상 부분은 유지한다.
# 기존 기능에서 원문 근거를 보존하며 완료 기준만 추가한 변경을 식별한다.
def independent_completion_appends(draft, after, touched):
    old = {(f.path, f.local_key): f for f in draft.fields}
    new = {(f.path, f.local_key): f for f in after.fields}
    result = set()
    for key in touched:
        path, row = key
        if path != "release_scope.features.done_criteria" or not row or key not in old or key not in new:
            continue
        a, b = old[key], new[key]
        identity = ("release_scope.features.name", row)
        if identity not in old or old[identity] != new.get(identity):
            continue
        if not isinstance(a.value, list) or not isinstance(b.value, list):
            continue
        if (len(b.value) > len(a.value) and b.value[:len(a.value)] == a.value
                and len(b.value) == len(set(b.value)) and set(a.quotes) <= set(b.quotes)
                and a.feature_keys == b.feature_keys and a.mode == b.mode):
            result.add(key)
    return frozenset(result)


# 정확히 인용한 신규 완료 기준만 분리해 더 작은 교정안을 만든다. 호출자는 새 후보를 독립 검토한다.
def trim_disputed_completion_appends(draft, candidate, patch, bad):
    touched = {(f.path, f.local_key) for f in patch.upsert}
    independent = independent_completion_appends(draft, candidate, touched)
    before = {(f.path, f.local_key): f for f in draft.fields}
    after = {(f.path, f.local_key): f for f in candidate.fields}
    removals = defaultdict(set)
    blocked = set()
    for issue, targets in bad:
        targets = set(targets)
        if len(targets) != 1 or issue.kind not in ('classification', 'regression', 'unsupported', 'distorted'):
            blocked.update(targets)
            continue
        key = next(iter(targets))
        if key not in independent:
            blocked.add(key)
            continue
        a, b = before[key].value, after[key].value
        # 인용 구간은 위치를 찾는 데 사용한다. 표현의 유사성만으로 삭제하지 않는다.
        quotes = set(re.findall(r'“([^”]+)”|‘([^’]+)’|"([^"\n]+)"', issue.description))
        quoted = {v for group in quotes for v in group if v}
        matches = quoted.intersection(b[len(a):])
        if len(matches) != 1 or quoted.intersection(a):
            blocked.add(key)
            continue
        removals[key].update(matches)
    if any(not targets for _, targets in bad):
        return None
    updates = []
    changed = False
    for item in patch.upsert:
        key = (item.path, item.local_key)
        if key in removals and key not in blocked and item.value == after[key].value:
            values = [v for v in item.value if v not in removals[key]]
            if values != before[key].value:
                item = item.model_copy(update={'value': values}, deep=True)
                changed = True
        updates.append(item)
    return StructuredPatch(remove=patch.remove, upsert=updates) if changed else None


# 교정안에서 독립적으로 검증할 수 있는 부분 변경을 찾는다.
def salvage_semantic_patch(template, base, draft, patch, allowed, verdict, source, start, end, report, *, separate_appends=False):
    from core.planning_logic import review_segments
    if not report.problems:
        return None
    active = patch
    deferred = set()
    segment_count = len(review_segments(source.text[start:end]))
    while report.problems:
        touched = {(f.path, f.local_key) for f in active.upsert} | {(r.path, r.local_key) for r in active.remove}
        bad = set()
        # 오류를 변경 대상에 안전하게 귀속할 수 없으면 기존의 전체 거부를 유지한다.
        for problem in report.problems:
            affected = set(problem.targets) & touched
            if not affected:
                return None
            bad.update(affected)
        removed = {(r.path, r.local_key) for r in active.remove}
        safe_clears = semantic_clear_targets(draft, allowed, verdict, template, segment_count) & removed
        if ('data_rules.storage_and_management', None) in touched:
            safe_clears = {target for target in safe_clears if target[0] != 'data_rules.fields.format_and_structure'}
        independent = independent_completion_appends(draft, report.normalized, touched - removed) if separate_appends else frozenset()
        bad = _atomic_deferred_targets(draft, touched, removed, safe_clears, verdict, template, segment_count, bad, independent_appends=independent)
        deferred.update(bad)
        active = StructuredPatch(remove=[r for r in active.remove if (r.path, r.local_key) not in bad],
                                 upsert=[f for f in active.upsert if (f.path, f.local_key) not in bad])
        proposed, errors = checked_semantic_draft(draft, active, allowed)
        if errors:
            return None
        candidate, report = inspect_candidate(template, base, proposed, source, start, end)
    if report.normalized == draft:
        return None
    return active, candidate, report, deferred

# 교정 전후 실제 값과 관계가 달라진 위치를 계산한다.
def exact_list_changes(changes):
    if not isinstance(changes, list):
        return []
    result = []
    for i, change in enumerate(changes):
        if not isinstance(change, dict):
            continue
        before, after = change.get('before'), change.get('after')
        if not isinstance(before, dict) or not isinstance(after, dict):
            continue
        path, key = change.get('path'), change.get('local_key')
        if not isinstance(path, str) or 'local_key' not in change:
            continue
        if any(f.get('path') != path or 'local_key' not in f or f['local_key'] != key for f in (before, after)):
            continue
        a, b = before.get('value'), after.get('value')
        if not isinstance(a, list) or not isinstance(b, list) or not all(isinstance(v, str) for v in a+b):
            continue
        positions = defaultdict(deque)
        for j, value in enumerate(b):
            positions[value].append(j)
        pairs, removed = [], []
        for j, value in enumerate(a):
            if positions[value]:
                pairs.append([j, positions[value].popleft()])
            else:
                removed.append(j)
        result.append({'change_index': i, 'path': path, 'local_key': key,
                       'preserved_pairs': pairs, 'removed_before_indices': removed,
                       'added_after_indices': sorted(j for q in positions.values() for j in q)})
    return result



# 두 후보를 비교해 실제로 추가·수정·삭제된 필드를 기록한다.
def actual_changes(before, after):
    old = {(f.path, f.local_key): f for f in before.fields}
    new = {(f.path, f.local_key): f for f in after.fields}
    return [{'path': p, 'local_key': k,
             'before': old[(p,k)].model_dump(mode='json') if (p,k) in old else None,
             'after': new[(p,k)].model_dump(mode='json') if (p,k) in new else None}
            for p,k in sorted(old.keys() | new.keys(), key=repr) if old.get((p,k)) != new.get((p,k))]

# 교정 대상과 직접/행/기능 의존 변경의 교집합. 유사한 이름으로 추측하지 않는다.
def issue_affects_changes(issue, changes, template, before=None, after=None):
    changed = {(c['path'], c['local_key']) for c in changes}
    affected = set()
    for target in issue_locations(issue):
        p,k = target.path,target.local_key
        if (p,k) in changed:
            affected.add((p,k))
        if p in template.rows:
            affected.update((cp,ck) for cp,ck in changed if ck == k and cp.rpartition('.')[0] == p)
        parent = p.rpartition('.')[0]
        if parent in template.rows and k is not None:
            # 신규 행/행 삭제/이름 변경의 영향은 같은 행 전체로 본다.
            ident = (parent+'.'+IDENTITIES[parent],k)
            if ident in changed:
                affected.update((cp,ck) for cp,ck in changed if ck == k and cp.rpartition('.')[0] == parent)
        # 기능의 이름/존재가 바뀌면 수정하지 않은 연결 필드도 영향을 받을 수 있다.
        if p in FEATURE_LINK_PATHS and before is not None and after is not None:
            keys = set()
            for draft in (before, after):
                for f in draft.fields:
                    if (f.path, f.local_key) == (p,k):
                        keys.update(normalized_feature_keys(f) or [])
            affected.update((cp,ck) for cp,ck in changed
                            if cp == 'release_scope.features.name' and ck in keys)
    return affected


# 동일한 근거/대상의 누락은 교정 작업만 묶는다. 오류 ID와 독립 판정은 합치지 않는다.
def shared_missing_repair_groups(issues, allowed, template, draft, segment_count):
    from extraction.response_normalization import MULTILINE_TEXT_FIELDS
    existing = {(f.path, f.local_key) for f in draft.fields
                if f.value not in (None, '', []) and not f.feature_keys}
    groups = {}
    for issue in unique_issues(issues):
        # 보류, 완료 조건, 관계, 신규 행, 복수 대상, 삭제 및 특수 증명은 기존 경로를 유지한다.
        if (issue.kind != 'missing' or issue._held_targets or issue._completion_gap
                or issue._completion_fact or issue._grounded_identity_targets
                or issue._pending_completion_overlap or len(issue.targets) != 1):
            continue
        target = issue.targets[0]
        path, key, action = target.path, target.local_key, target.action
        if (action != 'upsert' or (path, key, action) not in allowed
                or (path, key) not in existing or path not in template.fields
                or path in FEATURE_LINK_PATHS or path in SYSTEM_OWNED_PATHS
                or path == 'release_scope.features.done_criteria'
                or path.rpartition('.')[2] == IDENTITIES.get(path.rpartition('.')[0])
                or not (template.fields[path] == 'list' or
                        (template.fields[path] == 'text' and path in MULTILINE_TEXT_FIELDS))):
            continue
        refs = tuple(sorted(set(issue.source_indices)))
        if not refs or any(n < 0 or n >= segment_count for n in refs):
            continue
        group = groups.setdefault((path, key, refs), [])
        iid = issue_id(issue)
        if iid not in group:
            group.append(iid)
    return [{'path': path, 'local_key': key, 'action': 'upsert',
             'source_indices': list(refs), 'issue_ids': ids}
            for (path, key, refs), ids in groups.items() if len(ids) > 1]


_SHARED_MISSING_GUIDANCE = (
    'shared_missing_repair_groups는 원문 번호와 교정 대상이 같은 누락 지적의 읽기 전용 작업 묶음이다. '
    '동일 의미라는 판정이나 새 교정 권한이 아니다. correction_feedback의 모든 issue_id를 확인한다. '
    '동일 사실의 반복 표현은 한 번만 반영하고, 조건·주체·수치·부정·대상 등이 다른 독립 사실은 모두 보존한다. '
    '전체 응답에서 동일 path/local_key에는 하나의 upsert fact만 반환하고 다른 묶음 및 개별 지적의 독립 사실도 그 값에 포함한다. repair_targets와 원문 근거 제한은 그대로 적용한다. '
    '기존 오류별 해결 여부 및 전체 재검증은 생략하지 않는다.'
)


# 검토 결과와 교정 계획만으로 모델 교정 요청을 구성한다.
def correction_request(payload, revision, plan, verdict, draft, state, template, segments, *, scoped,
                       field_audit_required, rejected_feedback):
    allowed = plan.allowed
    request = {**payload, 'revision': revision, 'repair_kind': 'semantic',
               'repair_targets': [{'path': path, 'local_key': key, 'action': action}
                                  for path, key, action in sorted(allowed, key=repr)],
               'correction_feedback': None if scoped else [i.model_dump(mode='json') for i in verdict.issues],
               'previous_draft': draft.model_dump(mode='json')}
    if scoped:
        # 사전 검사에서 보류된 문제만 교정 지시에서 뺀다. 전체 판정은 독립 재검증과 최종 검증에 그대로 사용한다.
        deferred = plan.original_allowed - allowed
        feedback = verdict.issues
        if deferred:
            feedback = []
            for issue in verdict.issues:
                rights = _issue_permissions(issue, template, len(segments), draft=draft, existing_state=state)
                if not rights or not (rights <= deferred):
                    feedback.append(issue)
        request.update(candidate_json=template.export(state),
                       candidate_rows=candidate_rows(draft, state),
                       correction_feedback=issue_records(feedback))
        for target in request['repair_targets']:
            t = (target['path'], target['local_key'], target['action'])
            target['source_indices'] = sorted(issue_source_candidates(verdict,t,template,len(segments)))
        if field_audit_required:
            request['repair_priorities'] = [{'issue_id':issue_id(i), 'verification_risk':issue_risk(i)}
                                            for i in feedback]
            groups = shared_missing_repair_groups(feedback, allowed, template, draft, len(segments))
            if groups:
                request['shared_missing_repair_groups'] = groups
                request['shared_missing_repair_guidance'] = _SHARED_MISSING_GUIDANCE
        if rejected_feedback is not None:
            request['previous_rejected_correction'] = rejected_feedback
    return request
