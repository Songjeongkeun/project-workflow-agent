# 의미 검토의 실제 대상·인용·판정 근거와 교정 권한을 검증해 입증되지 않은 변경을 차단한다.

from __future__ import annotations
import re
from collections import defaultdict
from core.planning_logic import review_segments, locate, TurnResult
from core.planning_schema import SYSTEM_OWNED_PATHS, CoverageTarget, IDENTITIES, FEATURE_LINK_PATHS
from extraction.semantic_references import (
    literal,
    read_cells,
    read_source_indices,
    normalize_semantic_row_targets,
    semantic_row_alias,
    quote_indices,
)
from extraction.semantic_correction import (
    inherit_new_row_evidence,
    ungrounded_patch_targets,
    preserve_missing_values,
    checked_semantic_draft,
    salvage_semantic_patch,
    actual_changes,
    issue_affects_changes,
    filter_semantic_patch,
    normalize_semantic_nulls,
    normalize_semantic_removal_paths,
    ungrounded_sensitive_targets,
    missing_scalar_overwrites,
    build_correction_plan,
)
from dataclasses import dataclass, field
from extraction.structured_contracts import (
    StructuredDraft,
    StructuredPatch,
    issue_id,
    hold_issue,
    issue_locations,
    semantic_issue_key,
)
from extraction.structured_candidate import canonical_semantic_patch, inspect_candidate
from extraction.semantic_evidence import changed_explicit_data_links, new_automatic_input_issues


# 동일 문구에서 숫자/부정만 바뀐 경우만 명백한 변형으로 판단한다.
# 일반적인 문장 유사도나 형태소 추정으로 내용을 삭제하거나 교정하지 않는다.
_NUM = re.compile(r'\d+(?:[.,]\d+)*')

_NEG_PAIRS = (('할수없다','할수있다'), ('할수없어','할수있어'), ('하지않는다','한다'), ('하지않아','해'),
              ('cannot','can'), ('mustnot','must'), ('isnotallowed','isallowed'))


# 직접 인용 문자열에서 비교할 수치 표현을 추출한다.
def _numeric_values(text):
    from decimal import Decimal, InvalidOperation
    out = []
    for token in _NUM.findall(text):
        # 명백한 천 단위 구분만 동일한 숫자로 인정한다.
        normal = token.replace(',', '') if re.fullmatch(r'\d{1,3}(?:,\d{3})+(?:\.\d+)?', token) else token
        try:
            out.append(Decimal(normal))
        except InvalidOperation:
            out.append(normal)
    return out

# 검토 판정에 포함된 주장과 근거를 수집한다.
def claims(value):
    values = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    return {literal(part): part for v in values if isinstance(v, str) for part in review_segments(v) if literal(part)}

# 직접 인용한 문장과 수치/극성만 다른 명백한 모순. 모델이 정상이라 해도 확인한다.
def literal_mutation_issues(draft, segments):
    from extraction.semantic_references import quote_indices
    from extraction.structured_contracts import SemanticIssue, SemanticTarget
    source = {literal(s): n for n, s in enumerate(segments)}
    signatures = defaultdict(list)
    for text, n in source.items():
        if _NUM.search(text):
            signatures[_NUM.sub('#', text)].append((text, n))
    errors = []
    for f in draft.fields:
        if f.path in SYSTEM_OWNED_PATHS:
            continue
        # 원문 위치가 실제로 연결된 동일 문장만 검사한다.
        cited = set(quote_indices(f.quotes, segments))
        for text, claim in claims(f.value).items():
            if text in source or len(text) < 8:
                continue
            matches = {n for original, n in signatures.get(_NUM.sub('#', text), [])
                       if n in cited and original != text and _NUM.search(text)
                       and _numeric_values(original) != _numeric_values(text)}
            for negative, positive in _NEG_PAIRS:
                for a,b in ((negative,positive),(positive,negative)):
                    if text.count(a) != 1:
                        continue
                    opposite = text.replace(a,b,1)
                    if opposite in source and source[opposite] in cited:
                        matches.add(source[opposite])
            if matches:
                errors.append(SemanticIssue(kind='distorted', description='직접 근거와 숫자 또는 허용/금지 표현이 달라진 주장: '+claim,
                              source_indices=sorted(matches), targets=[SemanticTarget(path=f.path,local_key=f.local_key,action='upsert')]))
    return errors

# 완전 삭제한 원문 문장 자체가 다른 값에도 없으면 자동 승인하지 않는다. 짧은 값, 이름, 우선순위, 추론된 문장은 이 리터럴 규칙의 대상이 아니다.
def lost_literal_deletions(changes, after, segments):
    from extraction.semantic_references import quote_indices
    from extraction.structured_contracts import SemanticIssue, SemanticTarget
    source = {literal(s): n for n,s in enumerate(segments) if len(literal(s)) >= 12}
    kept = {k for f in after.fields for k in claims(f.value)}
    result = []
    for c in changes:
        before = c['before']
        if not before or c['after'] is not None or c['path'] in SYSTEM_OWNED_PATHS:
            continue
        refs = set(quote_indices(before['quotes'], segments))
        lost = {source[k] for k in claims(before['value']) if k in source and k not in kept and source[k] in refs}
        if lost:
            result.append(SemanticIssue(kind='regression', description='직접 원문 사실 전체가 삭제되어 다른 저장 위치에서 확인되지 않아 자동 채택을 보류함.',
                          source_indices=sorted(lost), targets=[SemanticTarget(path=c['path'],local_key=c['local_key'],action='upsert')]))
    return result


# 검토 대상이 실제 교정 대상의 경로·행과 일치하는지 확인한다.
def _target_matches(target, field, template):
    return (target.local_key == field.local_key and
            (target.path == field.path or target.path in template.rows and field.path.rpartition('.')[0] == target.path))

# 모든 실제 필드/관계에 대한 검토 영수증을 검사한다. 없는 필드를 억지로 생성하지 않는다.
def field_audit_errors(verdict, draft, template, state):
    from extraction.semantic_references import normalize_semantic_verdict
    audit = verdict.field_audit
    if audit is None:
        return ['semantic_field_audit_missing']
    fields = draft.fields
    errors, seen = [], set()
    normalized = normalize_semantic_verdict(verdict, draft, template, state).issues
    supported = set(audit.supported)
    def add(n):
        if not 0 <= n < len(fields) or n in seen:
            errors.append('semantic_field_audit_invalid_or_duplicate_index:' + str(n))
            return False
        seen.add(n)
        return True
    for n in audit.supported:
        add(n)
    for receipt in audit.problems:
        n = receipt.field_index
        valid = add(n)
        if (not receipt.issue_indices or len(set(receipt.issue_indices)) != len(receipt.issue_indices)
                or any(not 0 <= i < len(normalized) for i in receipt.issue_indices)):
            errors.append('semantic_field_audit_invalid_issue_indices:' + str(n))
        elif valid and not all(any(_target_matches(t, fields[n], template) for t in normalized[i].targets)
                               for i in receipt.issue_indices):
            errors.append('semantic_field_audit_issue_target_mismatch:' + str(n))
    for receipt in audit.uncertain:
        add(receipt.field_index)
        if not receipt.reason.strip():
            errors.append('semantic_field_audit_uncertain_without_reason:' + str(receipt.field_index))
    if seen != set(range(len(fields))):
        missing = sorted(set(range(len(fields))) - seen)
        errors.append('semantic_field_audit_incomplete:' + ','.join(map(str, missing)))
    # 기존 필드에 대한 왜곡/무근거/분류 오류를 동시에 정상이라고 승인하지 못한다.
    for i in normalized:
        if i.kind not in ('distorted', 'unsupported', 'regression', 'classification'):
            continue
        for n in sorted(supported):
            if 0 <= n < len(fields) and any(_target_matches(t, fields[n], template)
                    and (t.path == fields[n].path or t.action == 'remove') for t in i.targets):
                errors.append('semantic_field_audit_conflicting_status:' + str(n))
    return list(dict.fromkeys(errors))

# 필드 검토에서 해결되지 않은 불확실성을 오류로 수집한다.
def field_uncertainty_issues(verdict, draft, segments):
    from extraction.semantic_references import quote_indices
    from extraction.structured_contracts import SemanticIssue
    if verdict.field_audit is None:
        return []
    from extraction.structured_contracts import SemanticTarget
    issues = []
    for r in verdict.field_audit.uncertain:
        f = draft.fields[r.field_index]
        issue = SemanticIssue(kind='classification', description='필드 의미 확인 보류: '+f.path+'@'+str(f.local_key)+' — '+r.reason,
                              source_indices=quote_indices(f.quotes, segments), targets=[])
        
        issue._stable_id = issue_id(issue)
        issue._held_targets = (SemanticTarget(path=f.path, local_key=f.local_key, action='upsert'),)
        issues.append(issue)
    return issues

# 오류 판정의 대상·원문 인용·현재값 증명이 유효한지 확인한다.
def assessment_errors(response, issues, window, template, draft, state):
    from extraction.structured_contracts import issue_id
    from extraction.semantic_references import candidate_aliases, actual_location
    segments = review_segments(window)
    expected = {issue_id(i): i for i in issues}
    aliases = candidate_aliases(draft, state)
    seen, errors = set(), []
    for a in response.assessments:
        issue = expected.get(a.issue_id)
        if issue is None or a.issue_id in seen or not a.reason.strip():
            errors.append('semantic_assessment_invalid_id_or_reason')
        seen.add(a.issue_id)
        if any(not 0 <= n < len(segments) for n in a.source_indices):
            errors.append('semantic_assessment_invalid_source_index')
        if any(not actual_location(t, template, state, aliases) and not (
                issue is not None and a.decision == 'confirmed' and a.basis in ('explicit', 'entailed')
                and _empty_assessment_location(t, issue, template, state, aliases)) for t in a.locations):
            errors.append('semantic_assessment_invalid_read_location')
        if a.current_evidence and (issue is None or a.decision != 'confirmed'
                or issue.kind != 'classification' or not issue.targets
                or any(t.path != _COMPLETION_PATH or t.action != 'upsert' for t in issue.targets)):
            errors.append('semantic_assessment_unexpected_current_evidence')
        if a.decision == 'confirmed':
            if a.basis not in ('explicit', 'entailed', 'absence') or not (a.current_claim.strip() or a.current_evidence):
                errors.append('semantic_assessment_confirmation_without_basis')
            if a.basis == 'absence':
                if issue is None or issue.kind != 'unsupported' or not a.locations:
                    errors.append('semantic_assessment_invalid_absence')
            elif not a.source_claim.strip() or not a.source_indices:
                errors.append('semantic_assessment_confirmation_without_source')
        if a.decision == 'rejected' and (a.basis not in ('explicit', 'entailed') or not a.locations or not a.source_indices
                                         or not a.current_claim.strip() or not a.source_claim.strip()):
            errors.append('semantic_assessment_rejection_without_existing_evidence')
    if seen != set(expected):
        errors.append('semantic_assessment_incomplete')
    return list(dict.fromkeys(errors))

# 실제 존재하는 빈 쓰기 대상을 확인하되 읽기 근거로 인정하지 않는다.
def _empty_assessment_location(location, issue, template, state, aliases):
    from core.planning_schema import Target, row_matches
    path = location.path
    if issue.kind not in ('missing', 'classification', 'relation') or path not in template.fields or path in SYSTEM_OWNED_PATHS:
        return False
    parent = path.rpartition('.')[0]
    def resolve(item):
        if parent not in template.rows:
            return {None} if item is None else set()
        return _claim_reference_rows(state, parent, item or '', aliases)
    rows = resolve(location.item)
    if len(rows) != 1 or not any(t.path == path and t.action == 'upsert' and resolve(t.local_key) == rows for t in issue.targets):
        return False
    cell = state.cells.get(Target(path=path, item=next(iter(rows))).key())
    return cell is None or cell.value in (None, '', [])


_COMPLETION_PATH = 'release_scope.features.done_criteria'


# 처음 지정한 서로 다른 기존 완료 기준의 실제 셀만 찾는다.
def _completion_target_cells(issue, state, aliases):
    declared = issue_locations(issue)
    if issue.kind != 'classification' or not declared or any(
            t.path != _COMPLETION_PATH or t.action != 'upsert' for t in declared):
        return None
    result = {}
    for t in declared:
        rows = _claim_reference_rows(state, 'release_scope.features', t.local_key or '', aliases)
        if len(rows) != 1:
            return None
        key = _COMPLETION_PATH + '@' + next(iter(rows))
        if key in result:
            return None
        result[key] = state.cells.get(key)
    return result


# 각 완료 기준에 서로 다른 행 단위 증명이 있는지 검사하고 빈 값은 읽기 근거에서 제외한다.
def _multi_completion_claim_matches(text, targets, located, state, aliases):
    if not targets:
        return False
    empty = {k for k, c in targets.items() if c is None or c.value in (None, '', [])}
    for key in targets:
        if key in empty:
            if not any(k.partition('@')[2] == key.partition('@')[2]
                       and k.partition('@')[0].rpartition('.')[0] == 'release_scope.features' for k in located):
                return False
        elif key not in located:
            return False
    absent = ('없음', '미기재', 'null', '[]')
    if empty == set(targets) and text.strip() in absent:
        return True
    clauses = [text.strip()] if len(targets) == 1 else re.split(r'\s+/\s+|\r?\n', text.strip())
    if len(clauses) != len(targets):
        return False
    seen = set()
    for clause in clauses:
        m = re.fullmatch(r'(.+?)\s+done_criteria:\s*(.+)', clause.strip())
        if m:
            name, quote = m.groups()
            rows = _claim_reference_rows(state, 'release_scope.features', name, aliases)
            keys = [k for k in targets if rows == {k.partition('@')[2]}]
        else:
            quote = clause.strip()
            keys = list(targets)
        def matches(k):
            if k in empty:
                return quote.strip() in absent
            value = targets[k].value
            
            return isinstance(value, list) and bool(literal(quote)) and any(
                isinstance(v, str) and literal(v) == literal(quote) for v in value)
        matched = [k for k in keys if matches(k)]
        if len(matched) != 1 or matched[0] in seen:
            return False
        seen.add(matched[0])
    return seen == set(targets)


# 각 완료 기준의 실제 증명을 확인하며 설명 문장으로 새 쓰기 권한을 만들지 않는다.
def _structured_completion_claim_matches(proofs, targets, located, state, aliases):
    if not targets or not proofs:
        return False
    seen = set()
    receipts = set()
    for proof in proofs:
        if proof.path != _COMPLETION_PATH or not proof.item:
            return False
        rows = _claim_reference_rows(state, 'release_scope.features', proof.item, aliases)
        if len(rows) != 1:
            return False
        key = _COMPLETION_PATH + '@' + next(iter(rows))
        receipt = (key, literal(proof.quote) if isinstance(proof.quote, str) else None)
        if key not in targets or receipt in receipts:
            return False
        cell = targets[key]
        if cell is None or cell.value in (None, '', []):
            if proof.quote is not None or not any(
                k.partition('@')[2] == key.partition('@')[2]
                and k.partition('@')[0].rpartition('.')[0] == 'release_scope.features'
                for k in located):
                return False
        elif (key not in located or not isinstance(cell.value, list)
              or not isinstance(proof.quote, str) or not literal(proof.quote)
              or not any(isinstance(v, str) and literal(v) == literal(proof.quote)
                         for v in cell.value)):
            return False
        seen.add(key)
        receipts.add(receipt)
    return seen == set(targets)


# 주장이 인용한 실제 레코드 행을 수집한다.
def _claim_reference_rows(state, path, text, aliases=None):
    from core.planning_schema import row_matches, compact
    rows = row_matches(state, path, text.strip(), aliases)
    
    
    local = (aliases or {}).get((path, compact(text)))
    if local in state.rows and state.rows[local].path == path:
        rows.add(local)
    return rows


# 정확한 기능 참조와 명시 목록만 사용하고 이름 일부로 대상을 추측하지 않는다.
def _feature_claim_ids(text, state, aliases=None):
    def one(value):
        matches = _claim_reference_rows(state, 'release_scope.features', value, aliases)
        return state.public_ids.get(next(iter(matches))) if len(matches) == 1 else None
    single = one(text)
    if single:
        return {single}
    parts = re.split(r'\s*[,;]\s*|\s+/\s+|\r?\n', text.strip())
    if len(parts) < 2 or any(not p.strip() for p in parts):
        return None
    ids = [one(p) for p in parts]
    return set(ids) if all(ids) and len(set(ids)) == len(ids) else None


# 관계가 있다는 주장이 실제 기능 연결과 근거에 맞는지 검사한다.
def _relation_claim_matches(text, cells, state, *, required_keys=None, aliases=None):
    links = {key: cell for key, cell in cells.items()
             if key.partition('@')[0] in FEATURE_LINK_PATHS and isinstance(cell.value, list)}
    if not links:
        return False
    required = set(required_keys if required_keys is not None else links)
    if not required or not required <= links.keys():
        return False
    
    
    if 'related_features:' in text:
        seen = set()
        for clause in re.split(r'\s+/\s+|\r?\n', text.strip()):
            m = re.fullmatch(r'(.+?)\s+related_features:\s*(.+)', clause.strip())
            if not m:
                return False
            label, value = m.groups()
            keys = []
            for key in required:
                path, _, rid = key.partition('@')
                rows = _claim_reference_rows(state, path.rpartition('.')[0], label, aliases)
                if rows == {rid}:
                    keys.append(key)
            if len(keys) != 1 or keys[0] in seen:
                return False
            ids = _feature_claim_ids(value, state, aliases)
            if not ids or not ids <= set(links[keys[0]].value):
                return False
            seen.add(keys[0])
        return seen == required
    ids = _feature_claim_ids(text, state, aliases)
    return bool(ids and len(required) == 1 and ids <= set(links[next(iter(required))].value))


# 저장된 값에 대한 주장이 실제 읽은 셀의 내용과 일치하는지 검사한다.
def _stored_claim_matches(text, cells, state=None, *, allow_compound=False):
    if not text.strip():
        return False
    for key, cell in cells.items():
        if key.partition('@')[0] in FEATURE_LINK_PATHS and state is not None:
            continue
        values = cell.value if isinstance(cell.value, list) else [cell.value]
        for value in values:
            if isinstance(value, bool):
                if text.strip().casefold() == str(value).lower():
                    return True
            elif isinstance(value, str) and locate(value, text.strip()) is not None:
                return True
        # A compound citation can name several exact values of one stored list.
        # Do not join unrelated cells, infer paraphrases, or change link proofs.
        if allow_compound and isinstance(cell.value, list) and key.partition('@')[0] not in FEATURE_LINK_PATHS:
            parts = [p.strip() for p in re.split(r'\s+/\s+|\r?\n', text.strip())]
            exact = {v.strip() for v in values if isinstance(v, str) and v.strip()}
            if len(parts) > 1 and len(set(parts)) == len(parts) and set(parts) <= exact:
                return True
    return state is not None and _relation_claim_matches(text, cells, state)

# 원문에 대한 주장이 실제 인용 구간 및 허용된 보조 근거와 일치하는지 검사한다.
def _source_claim_matches(text, refs, segments, *, original_refs=(), supporting_refs=(), required_ref_groups=()):
    # 단일 인용을 먼저 검사한다. 공백으로 구분된 / 또는 줄바꿈만 복수 인용 구분자로 허용한다.
    # 각 인용 전체가 제출한 번호에 존재해야 하며 빈 조각/설명/가짜 인용은 허용하지 않는다.
    if not text.strip() or not refs or any(not 0 <= n < len(segments) for n in refs):
        return False
    def matches(part):
        return {n for n in refs if locate(segments[n], part.strip()) is not None}
    whole = matches(text)
    if whole:
        return ((not original_refs or bool(whole.intersection(original_refs)))
                and all(whole.intersection(group) for group in required_ref_groups))
    parts = re.split(r'\s+/\s+|\r?\n', text.strip())
    if len(parts) < 2 or any(not part.strip() for part in parts):
        return False
    matched = [matches(part) for part in parts]
    if not all(matched):
        return False
    
    
    
    allowed = set(original_refs) | set(supporting_refs)
    return ((not original_refs or (
        any(m.intersection(original_refs) for m in matched)
        and all(m.intersection(allowed) for m in matched)))
        and all(any(m.intersection(group) for m in matched) for group in required_ref_groups))


# 빈 값의 실제 대상이 존재하는지 확인한다. 공란 자체를 요구사항 근거로 사용하지 않는다.
def _empty_target_matches(issue, template, state, aliases, located):
    from core.planning_schema import Target, row_matches
    if issue.kind not in ('missing', 'relation', 'classification') or not issue.targets:
        return False
    # 새 행의 누락은 기존 행의 빈 속성과 다르다. 신원 필드가 명시된 새 행만 허용한다.
    # 존재하지 않는 내부/공개 ID, 모호한 이름, 링크만 있는 새 행에는 권한을 주지 않는다.
    new_rows = set()
    if issue.kind in ('missing', 'classification'):
        for target in issue.targets:
            parent = target.path if target.path in template.rows else target.path.rpartition('.')[0]
            item = target.local_key
            if (parent in template.rows and item and item.strip() and target.action == 'upsert'
                    and (target.path == parent + '.' + IDENTITIES[parent]
                         or target.path == parent and issue.kind == 'missing')
                    and not re.fullmatch(r'(?:FEAT|SCR)-[0-9]+|R[0-9]+', item.strip(), re.I)
                    and not row_matches(state, parent, item, aliases)
                    and not any(row.path == parent and semantic_row_alias(row.label) == semantic_row_alias(item)
                                for row in state.rows.values())):
                new_rows.add((parent, item))
    for target in issue.targets:
        if target.action != 'upsert' or target.path in SYSTEM_OWNED_PATHS:
            return False
        if target.path in template.rows:
            if (target.path, target.local_key) not in new_rows:
                return False
            continue
        if target.path not in template.fields:
            return False
        parent = target.path.rpartition('.')[0]
        item = target.local_key
        if parent in template.rows:
            rows = row_matches(state, parent, item or '', aliases)
            if not rows and (parent, item) in new_rows:
                continue
            if len(rows) != 1:
                return False
            item = next(iter(rows))
            # 모델이 실제 대상 행의 읽기 가능한 근거를 제출해야 한다.
            if not any(k.partition('@')[2] == item and k.partition('@')[0].rpartition('.')[0] == parent for k in located):
                return False
        elif item is not None:
            return False
        cell = state.cells.get(Target(path=target.path, item=item).key())
        if cell is not None and cell.value not in (None, '', []):
            return False
    return True

# 새 행의 명시된 이름과 원문 근거만 확인하며 읽기 참조를 쓰기 권한으로 확대하지 않는다.
def _grounded_new_identity_claim(issue, check, template, state, aliases, located, segments):
    refs = set(check.source_indices) & set(issue.source_indices)
    if issue.kind not in ('missing', 'classification') or not issue.targets or not refs:
        return False
    if not _empty_target_matches(issue, template, state, aliases, located):
        return False
    for target in issue.targets:
        parent = target.path.rpartition('.')[0]
        if parent not in template.rows or target.path != parent + '.' + IDENTITIES[parent]:
            return False
        name = target.local_key or ''
        if not name.strip() or locate(check.source_claim, name) is None or locate(check.current_claim, name) is None:
            return False
        
        proved = False
        for key, cell in located.items():
            if not _stored_claim_matches(check.current_claim, {key: cell}, state):
                continue
            if any(0 <= n < len(segments) and locate(segments[n], name) is not None
                   and any(locate(segments[n], e.quote) is not None or locate(e.quote, segments[n]) is not None
                           for e in cell.evidence if e.quote.strip()) for n in refs):
                proved = True
                break
        if not proved:
            return False
    return True


# 기존 완료 기준의 분류 오류를 취소할 때 그 실제 필드의 증명이 포함됐는지 검사한다.
def completion_rejection_locations_ok(issue, state, aliases, located):
    cells = _completion_target_cells(issue, state, aliases)
    if not cells:
        return True
    required = {k for k, c in cells.items() if c is not None and c.value not in (None, '', [])}
    return required <= located.keys()


# 새 쓰기 권한은 만들지 않는다. 충분히 입증된 기존 오류만 기존 권한을 유지한다.
def apply_assessments(response, original, template, draft, state, segments):
    from extraction.semantic_references import candidate_aliases, normalize_semantic_verdict
    from extraction.structured_contracts import issue_id, unique_issues
    from extraction.structured_contracts import StructuredVerdict
    checks = {a.issue_id: a for a in response.assessments}
    aliases = candidate_aliases(draft, state)
    results = []
    for i in original.issues:
        check = checks.get(issue_id(i))
        if check is None:
            results.append(i)
            continue
        supplied = set(check.source_indices)
        original_refs = set(i.source_indices)
        stored = read_source_indices(check.locations, template, state, aliases, segments)
        located = {k: cell for loc in check.locations for k,cell in read_cells(loc, template, state, aliases).items()}
        targets = {k: cell for t in i.targets for k,cell in read_cells(
            CoverageTarget(path=t.path, item=t.local_key), template, state, aliases).items()}
        relation_audit = (i.kind == 'relation' and i.targets
                          and all(t.path in FEATURE_LINK_PATHS for t in i.targets))
        # 관계 오류 기각은 실제 대상 링크의 인용으로 입증한다. 원문 번호만
        # 추가하거나 다른 행의 증거로 대신할 수 없다. 복수 대상도 각각 확인한다.
        rejected_relation = relation_audit and check.decision == 'rejected'
        target_groups = []
        if (rejected_relation and targets and len(targets) == len(i.targets)
                and targets.keys() <= located.keys()):
            target_groups = [read_source_indices([CoverageTarget(path=t.path, item=t.local_key)],
                              template, state, aliases, segments) for t in i.targets]
        target_refs = set().union(*target_groups)
        supporting_refs = (target_refs if rejected_relation else stored if (
            relation_audit and check.decision == 'confirmed' and check.basis == 'entailed') else ())
        source_claim_ok = _source_claim_matches(check.source_claim, supplied, segments,
            original_refs=original_refs, supporting_refs=supporting_refs,
            required_ref_groups=target_groups)
        rejection_current_ok = _stored_claim_matches(check.current_claim, located, state,
            allow_compound=(check.decision == 'rejected' and len(i.targets) == len(targets) == len(located) == 1
                            and targets.keys() == located.keys()))
        if rejected_relation:
            source_claim_ok = bool(target_groups) and all(target_groups) and source_claim_ok
            rejection_current_ok = _relation_claim_matches(
                check.current_claim, located, state, required_keys=set(targets), aliases=aliases)
        
        
        claim_targets = {k: cell for k, cell in targets.items()
                         if k.partition('@')[0] not in FEATURE_LINK_PATHS or k in located}
        link_targets = {k for k in targets if k.partition('@')[0] in FEATURE_LINK_PATHS}
        declared_links = [t for t in i.targets if t.path in FEATURE_LINK_PATHS]
        grounded_identity = False
        if link_targets:
            current_ok = (len(link_targets) == len(declared_links) and
                          _relation_claim_matches(check.current_claim, claim_targets, state,
                                                  required_keys=link_targets, aliases=aliases))
        elif (i.kind == 'classification' and i.targets
              and all(t.path == _COMPLETION_PATH and t.action == 'upsert' for t in i.targets)):
            completion_cells = _completion_target_cells(i, state, aliases)
            if check.current_evidence:
                current_ok = _structured_completion_claim_matches(
                    check.current_evidence, completion_cells, located, state, aliases)
            else:
                current_ok = bool(completion_cells and _multi_completion_claim_matches(
                    check.current_claim, completion_cells, located, state, aliases))
                
                if (not current_ok and completion_cells and len(completion_cells) == 1
                        and 'done_criteria:' not in check.current_claim
                        and set(completion_cells) <= located.keys() and targets):
                    current_ok = _stored_claim_matches(check.current_claim, claim_targets, state)
        elif targets:
            current_ok = _stored_claim_matches(check.current_claim, claim_targets, state)
        else:
            current_ok = (check.current_claim.strip() in ('없음', '미기재', 'null', '[]')
                          and _empty_target_matches(i, template, state, aliases, located))
            if not current_ok:
                grounded_identity = _grounded_new_identity_claim(i, check, template, state, aliases, located, segments)
                current_ok = grounded_identity
        absence_ok = (check.basis == 'absence' and i.kind == 'unsupported' and targets
                      and bool(targets.keys() & located.keys()) and current_ok)
        if check.decision == 'confirmed' and (absence_ok or
                check.basis in ('explicit', 'entailed') and source_claim_ok and current_ok
                and (not original_refs or supplied & original_refs)):
            if not original_refs and i.targets:
                # A negative/absence finding cannot authorize a replacement
                # for which the existing correction contract requires a source.
                # Reuse the plan's preflight; the original target and issue ID
                # remain unchanged. The existing adjudication retry can prove it.
                single = normalize_semantic_verdict(StructuredVerdict(valid=False, issues=[i]),
                                                     draft, template, state)
                plan = build_correction_plan(single, template, len(segments), draft, state, scoped=True)
                if plan.original_allowed and not plan.allowed:
                    # New source scope is accepted only when explicitly cited
                    # by the independent reviewer and tied to the very same
                    # existing field, never from an absence verdict or a guess.
                    if (check.basis == 'explicit' and len(i.targets) == len(targets) == len(located) == 1
                            and targets.keys() == located.keys() and supplied <= stored
                            and _source_claim_matches(check.source_claim, supplied, segments,
                                required_ref_groups=[{n} for n in supplied])):
                        accepted = i.model_copy(deep=True)
                        accepted._stable_id = issue_id(i)
                        accepted.source_indices = sorted(supplied)
                        results.append(accepted)
                    else:
                        results.append(hold_issue(i, '기존 값을 교체할 명시 원문 근거 확인 보류'))
                    continue
            if grounded_identity:
                accepted = i.model_copy(deep=True)
                accepted._grounded_identity_targets = tuple((t.path, t.local_key) for t in i.targets)
                results.append(accepted)
            else:
                results.append(i)
        elif (check.decision == 'rejected' and completion_rejection_locations_ok(i, state, aliases, located) and source_claim_ok and rejection_current_ok
              and supplied & stored and (not original_refs or supplied & original_refs)):
            # 실제 기존 근거와 연결된 반박만 교정 대상에서 제외한다.
            continue
        else:
            results.append(hold_issue(i, '독립 판단 보류: '+check.reason))
    results = unique_issues(results)
    return StructuredVerdict(valid=not results, issues=results)


# `PatchValidation`의 errors · candidate · draft · patch 필드와 검증 계약을 정의한다.
@dataclass
class PatchValidation:
    # 검사에 실패하면 채택 가능한 후보를 반환하지 않는다.
    errors: list[str] = field(default_factory=list)
    candidate: TurnResult | None = None
    draft: StructuredDraft | None = None
    patch: StructuredPatch | None = None


# 대상 정규화 → 권한 → 근거 → 구조 검증 → 독립 부분 복구 순서로 검사한다.
def validate_semantic_correction(raw_patch, *, template, base, draft, previous_state, verdict,
                                 plan, source, start, end, segments, scoped,
                                 field_audit_required, revision, trace, explicit_links=None):
    allowed = plan.allowed
    original_allowed = plan.original_allowed
    new_row_scopes = plan.new_row_scopes
    clear_targets = plan.clear_targets
    # 원시 번호 변환 후/권한 검사 전의 실제 모델 교정안도 진단 기록으로 남긴다.
    if scoped and trace:
        trace('structured_semantic_patch_received', {'window_start': start, 'revision': revision,
              'patch': raw_patch.model_dump(mode='json')})
    # 유일한 행 별칭만 원래 키로 돌린 후 작업별 권한을 검사한다.
    path_patch = normalize_semantic_removal_paths(raw_patch, draft, allowed, template)
    if trace and path_patch != raw_patch:
        trace('structured_semantic_removal_path_normalized', {'window_start': start, 'revision': revision,
              'changes': [{'before': old.path, 'after': new.path, 'local_key': new.local_key}
                          for old,new in zip(raw_patch.remove,path_patch.remove) if old.path != new.path]})
    normalized_patch = normalize_semantic_row_targets(path_patch, draft, allowed, template, previous_state)
    if trace and normalized_patch != raw_patch:
        trace('structured_semantic_row_keys_normalized', {'window_start': start, 'revision': revision,
              'changes': [{'path': old.path, 'before': old.local_key, 'after': new.local_key}
                          for old, new in zip([*raw_patch.upsert, *raw_patch.remove],
                                              [*normalized_patch.upsert, *normalized_patch.remove])
                          if old.local_key != new.local_key]})
    from extraction.structured_candidate import normalize_correction_feature_references
    normalized_patch, ambiguous_references = normalize_correction_feature_references(normalized_patch, draft, previous_state)
    # 보관 정책도 동시에 수정하는 경우 중복으로 판정한 형식 정보의 암묵 삭제는 허용하지 않는다.
    # 검토자가 명시한 remove는 이전과 같은 권한 및 전체 재검토를 따른다.
    patch_allowed = allowed
    if any(f.path == 'data_rules.storage_and_management'
           and (f.path, f.local_key, action) in original_allowed
           for fields, action in ((normalized_patch.upsert, 'upsert'), (normalized_patch.remove, 'remove'))
           for f in fields):
        patch_allowed = allowed - {(*target, 'remove') for target in clear_targets
            if target[0] == 'data_rules.fields.format_and_structure' and (*target, 'remove') not in original_allowed}
    patch, ignored = filter_semantic_patch(normalized_patch, patch_allowed)
    if ignored and trace:
        trace('structured_semantic_scope_filtered', {'window_start': start, 'revision': revision,
              'ignored_targets': [{'path': p, 'local_key': k, 'action': a} for p, k, a in ignored]})
    grounded_identities = {target for issue in verdict.issues if issue.targets
                           for target in issue._grounded_identity_targets}
    for item in patch.upsert:
        if (item.path, item.local_key) in grounded_identities and (
                not isinstance(item.value, str) or semantic_row_alias(item.value) != semantic_row_alias(item.local_key)):
            return PatchValidation(errors=['semantic_new_identity_value_mismatch:' + item.path + '@' + str(item.local_key)])
        parent, _, leaf = item.path.rpartition('.')
        is_new_identity = (parent in template.rows and leaf == IDENTITIES[parent]
                           and not any(f.path == item.path and f.local_key == item.local_key for f in draft.fields))
        if (((parent, item.local_key) in new_row_scopes or scoped and is_new_identity) and parent in IDENTITIES and leaf == IDENTITIES[parent]
                and isinstance(item.value, str) and any(
                    row.path == parent and semantic_row_alias(row.label) == semantic_row_alias(item.value)
                    for row in previous_state.rows.values())):
            return PatchValidation(errors=['semantic_new_row_matches_existing:' + item.path + '@' + str(item.local_key)])
    patch, effective_allowed, cleared = normalize_semantic_nulls(
        draft, patch, patch_allowed, verdict, template, len(segments))
    if cleared and trace:
        trace('structured_semantic_null_normalized', {'window_start': start, 'revision': revision,
              'targets': [{'path': p, 'local_key': k} for p, k in sorted(cleared, key=repr)]})
    if scoped:
        patch, inherited = inherit_new_row_evidence(draft, patch, verdict, template, segments, effective_allowed)
        if inherited and trace:
            trace('structured_semantic_new_row_evidence_provisional', {'window_start': start, 'revision': revision,
                  'targets': inherited})
    bad_evidence = ungrounded_sensitive_targets(patch, verdict, template, segments) if scoped else set()
    if field_audit_required:
        bad_evidence |= ungrounded_patch_targets(patch, verdict, template, segments, draft=draft)
    bad_overwrites = missing_scalar_overwrites(draft, patch, verdict, template, len(segments)) if scoped else set()
    patch = canonical_semantic_patch(draft, patch)
    patch = preserve_missing_values(draft, patch, verdict, template, len(segments),
                                    deduplicate_complete_sentences=scoped)
    if scoped and trace:
        trace('structured_semantic_patch_prevalidated', {'window_start': start, 'revision': revision,
              'patch': patch.model_dump(mode='json'), 'invalid_evidence_targets': sorted(bad_evidence,key=repr)})
    proposed, errors = checked_semantic_draft(draft, patch, effective_allowed)
    if errors:
        return PatchValidation(errors=errors)
    candidate, report = inspect_candidate(template, base, proposed, source, start, end)
    for target in sorted(ambiguous_references & {(f.path, f.local_key) for f in patch.upsert}, key=repr):
        report.add('semantic_ambiguous_candidate_feature_reference:' + str(target), [target])
    for target in sorted(bad_evidence, key=repr):
        report.add('semantic_sensitive_field_evidence_outside_scope:' + str(target), [target])
    for target in sorted(bad_overwrites, key=repr):
        report.add('semantic_missing_scalar_overwrite:' + str(target), [target])
    if scoped and field_audit_required:
        for issue in new_automatic_input_issues(draft, report.normalized, source.text[start:end], segments):
            report.add('semantic_automatic_data_as_user_input:' + issue.description,
                       [(t.path, t.local_key) for t in issue.targets])
    protected_links = explicit_links or {}
    for target in changed_explicit_data_links(draft, report.normalized, protected_links):
        report.add('semantic_explicit_data_link_changed:' + str(target), [target])
    if report.issues:
        # 구조 오류 또는 민감 근거 오류 하나 때문에 안전한 다른 교정까지 버리지 않는다.
        partial = salvage_semantic_patch(template, base, draft, patch, effective_allowed,
                                         verdict, source, start, end, report)
        if partial is None:
            return PatchValidation(errors=report.issues)
        original_issues = report.issues
        patch, candidate, report, deferred = partial
        if trace:
            trace('structured_semantic_validation_filtered', {'window_start': start, 'revision': revision,
                  'issues': original_issues,
                  'deferred_targets': [{'path': p, 'local_key': k} for p, k in sorted(deferred, key=repr)]})
    next_candidate, next_draft = candidate, report.normalized
    if scoped and field_audit_required:
        # Partial salvage must not reintroduce a contradiction via another changed field.
        remaining = new_automatic_input_issues(draft, next_draft, source.text[start:end], segments)
        if remaining:
            return PatchValidation(errors=['semantic_automatic_data_as_user_input:' + i.description for i in remaining])
    if changed_explicit_data_links(draft, next_draft, protected_links):
        return PatchValidation(errors=['semantic_explicit_data_link_changed'])
    accepted_patch = patch
    if scoped and trace:
        trace('structured_semantic_patch_candidate', {'window_start': start, 'revision': revision,
              'patch': patch.model_dump(mode='json'), 'changes': actual_changes(draft,next_draft)})
    return PatchValidation(candidate=next_candidate, draft=next_draft, patch=accepted_patch)


# 기존 관계 누락에 대한 한정된 증명만 확인하고 미해결 오류는 그대로 유지한다.
def _preexisting_missing_relation(issue, affected, changes, before, after):
    from extraction.structured_candidate import normalized_feature_keys
    if (issue.kind != 'relation' or not issue.targets or not issue.source_indices
            or not affected or any(c['path'] not in FEATURE_LINK_PATHS for c in changes)):
        return False
    for change in changes:
        if not change['after'] or change['before'] and (
                change['before']['mode'] != change['after']['mode']
                or not set(change['before']['feature_keys']) <= set(change['after']['feature_keys'])
                or not set(change['before']['quotes']) <= set(change['after']['quotes'])):
            return False
    
    
    desc = issue._original_description or issue.description
    import json
    marker = re.search(r'missing_feature_refs:\s*(\[.*\])\s*$', desc)
    if marker:
        try:
            names = json.loads(marker.group(1))
        except (ValueError, TypeError):
            return False
        if not isinstance(names, list) or not names or not all(isinstance(n, str) and n.strip() for n in names):
            return False
        named = set(names)
    else:
        
        tail = re.search(r'기존 연결은 유지하고\s+(.+?)\s*추가해야\s*합니다\.?\s*$', desc)
        if not tail:
            return False
        named = set(re.findall(r"['\"]([^'\"]+)['\"]", tail.group(1)))
    if not named:
        return False
    features = [f for f in before.fields if f.path == 'release_scope.features.name']
    wanted = set()
    for name in named:
        matches = {f.local_key for f in features if f.value == name or f.local_key == name}
        if len(matches) != 1:
            return False
        wanted.update(matches)
    old = {(f.path, f.local_key): f for f in before.fields}
    new = {(f.path, f.local_key): f for f in after.fields}
    for target in issue.targets:
        key = (target.path, target.local_key)
        if target.path not in FEATURE_LINK_PATHS or target.action != 'upsert' or key not in old or key not in new:
            return False
        prior = set(normalized_feature_keys(old[key]) or [])
        later = set(normalized_feature_keys(new[key]) or [])
        
        
        if not prior <= later or wanted & (prior | later):
            return False
    return True


# Completion conditions reported again with a narrower scope are not necessarily new damage.
# Only the independent auditor can create the internal gap marker. The recheck must
# preserve that *same* unresolved issue; it cannot dismiss either issue by shared source alone.
_COMPLETION_PATH = 'release_scope.features.done_criteria'


def completion_gap_scope(issue):
    if (issue.kind != 'classification' or not issue.targets or issue._held_targets
            or len(issue.source_indices) != 1):
        return None
    keys = {(t.path, t.local_key) for t in issue.targets
            if t.path == _COMPLETION_PATH and t.local_key and t.action == 'upsert'}
    if len(keys) != len(issue.targets):
        return None
    return issue.source_indices[0], keys


def _append_only_list_value(change, segments):
    """Exact prefix/evidence preservation for a verified existing list."""
    a, b = change['before'], change['after']
    return bool(a and b and a['mode'] == b['mode'] and not a['feature_keys'] and not b['feature_keys']
                and isinstance(a['value'], list) and isinstance(b['value'], list)
                and len(b['value']) > len(a['value']) and b['value'][:len(a['value'])] == a['value']
                and set(a['quotes']) <= set(b['quotes']) and b['quotes']
                and all(quote_indices([q], segments) for q in b['quotes'])
                and all(isinstance(v, str) and v.strip() for v in b['value']))


def _append_only_completion_change(change, segments):
    return bool(change['path'] == _COMPLETION_PATH and change['local_key']
                and _append_only_list_value(change, segments))


def append_only_completion_changes(changes, before, after, segments):
    """Prove exact preservation, not paraphrase equivalence. Fail closed on any other edit."""
    return bool(changes and segments and changes == actual_changes(before, after)
                and all(_append_only_completion_change(c, segments) for c in changes))


def _append_only_existing_feature_link(change, before, after, segments):
    """Check preservation only; normal authorization and independent recheck still apply.

    Mixed repairs may add relationships to existing rows. They must not change the
    row identity, remove an existing link, rewrite a value or discard its evidence.
    Restrict this proof to the canonical feature-key representation of a link.
    """
    a, b = change['before'], change['after']
    if (change['path'] not in FEATURE_LINK_PATHS or not change['local_key'] or not a or not b
            or a['mode'] != 'set' or b['mode'] != 'set'
            or a['value'] is not None or b['value'] is not None
            or not a['quotes'] or not b['quotes'] or not set(a['quotes']) <= set(b['quotes'])
            or any(not quote_indices([q], segments) for q in b['quotes'])):
        return False
    old, new = a['feature_keys'], b['feature_keys']
    if (not old or len(new) <= len(old) or new[:len(old)] != old
            or len(set(new)) != len(new) or any(not isinstance(k, str) or not k.strip() for k in new)):
        return False
    parent = change['path'].rpartition('.')[0]
    identity_path = parent + '.' + IDENTITIES[parent]
    def identities(draft, path):
        fields = [f for f in draft.fields if f.path == path and f.local_key and isinstance(f.value, str) and f.value.strip()]
        if len({f.local_key for f in fields}) != len(fields):
            return {}
        return {f.local_key: f for f in fields}
    old_rows, new_rows = identities(before, identity_path), identities(after, identity_path)
    key = change['local_key']
    if key not in old_rows or old_rows[key] != new_rows.get(key):
        return False
    old_features = identities(before, 'release_scope.features.name')
    new_features = identities(after, 'release_scope.features.name')
    return all(k in old_features and old_features[k] == new_features.get(k) for k in new)


def append_only_completion_progress(changes, before, after, segments):
    """Permit a verified completion append alongside independent, additive existing links.

    The full actual diff must be accounted for. This is not evidence of the new
    link's meaning or an authorization to change it; the normal correction and
    recheck validators remain mandatory. Reject every other mutation.
    """
    if not changes or not segments or changes != actual_changes(before, after):
        return False
    return (any(c['path'] == _COMPLETION_PATH for c in changes)
            and all(_append_only_completion_change(c, segments) if c['path'] == _COMPLETION_PATH
                    else _append_only_existing_feature_link(c, before, after, segments) for c in changes))


def _independent_mixed_completion_progress(previous, checked, changes, before, after, segments, template):
    """Keep a pending completion append alongside independently resolved existing-row edits.

    The receipt is bound to the actual diff and source. Identity changes, field
    deletion, shared classifications and unresolved/new errors remain guarded
    by the original validators; this is never a final acceptance decision.
    """
    proof = checked._completion_progress_proof
    if (proof is None or proof[:3] != (tuple(segments), before, after)
            or changes != actual_changes(before, after)):
        return False
    completion = [c for c in changes if c['path'] == _COMPLETION_PATH]
    extra = [c for c in changes if c['path'] != _COMPLETION_PATH
             and not _append_only_existing_feature_link(c, before, after, segments)]
    if not completion or not extra or not all(_append_only_completion_change(c, segments) for c in completion):
        return False
    old = {(f.path, f.local_key): f for f in before.fields}
    new = {(f.path, f.local_key): f for f in after.fields}
    pending_ids = {issue_id(i) for i in checked.issues}
    for c in extra:
        path, key = c['path'], c['local_key']
        parent = path.rpartition('.')[0]
        target = (path, key)
        if target not in proof[3] or c['after'] is None:
            return False
        # A standalone list can be independently extended without changing an
        # identity or removing any existing policy. Scalars and replacements
        # retain the old, conservative rejection rule.
        standalone_append = (key is None and parent not in template.rows
                             and template.fields.get(path) == 'list'
                             and _append_only_list_value(c, segments))
        if not standalone_append:
            if not key or parent not in template.rows or parent == 'release_scope.features':
                return False
            identity = (parent + '.' + IDENTITIES[parent], key)
            if identity not in old or old[identity] != new.get(identity):
                return False
        # A distinct field is not independent if a prior issue couples it to
        # another edit. A held duplicate on the same standalone list cannot
        # grant permission; a separately authorized, resolved finding must
        # already have produced the candidate-bound proof above.
        for i in previous.issues:
            if target not in issue_affects_changes(i, changes, template, before, after):
                continue
            locations = issue_locations(i)
            if (len(locations) != 1 or
                    (locations[0].path, locations[0].local_key, locations[0].action) != (*target, 'upsert')
                    or issue_id(i) in pending_ids
                    or (i._held_targets and not (standalone_append and i.kind == 'missing'))):
                return False
    return True


def _retained_completion_overlap(issue, previous, checked, changes, before, after, segments, template):
    """Allow partial progress only; retain all findings and the full final review requirement."""
    if checked.valid or not issue._pending_completion_overlap:
        return False
    scope = completion_gap_scope(issue)
    if scope is None or not 0 <= scope[0] < len(segments):
        return False
    if not (append_only_completion_progress(changes, before, after, segments)
            or _independent_mixed_completion_progress(previous, checked, changes, before, after, segments, template)):
        return False
    pending = {issue_id(i): i for i in checked.issues if i._completion_gap}
    for old in previous.issues:
        iid = issue_id(old)
        if not old._completion_gap or iid not in issue._pending_completion_overlap or iid not in pending:
            continue
        prior, remaining = completion_gap_scope(old), completion_gap_scope(pending[iid])
        if (prior and remaining and prior == remaining and scope[0] == prior[0]
                and scope[1] <= prior[1]):
            return True
    return False


def certified_completion_gap(issue):
    return bool(issue._completion_gap and issue._completion_fact and completion_gap_scope(issue)
                and issue._completion_fact['fact']['fact_id'].startswith('S')
                and issue._completion_fact['fact']['disposition'] == 'required')


def _matching_final_completion_proof(verdict, draft, segments):
    proof = verdict._final_completion_proof
    if (not verdict.valid and verdict.issues and proof is not None
            and proof[:2] == (tuple(segments), draft) and proof[2] == tuple(verdict.issues)):
        return proof
    return None


def verified_final_completion_gaps(verdict, draft, segments):
    """A final general pass followed only by independently certified missing criteria.

    This receipt never means the candidate is complete. Keep every missing
    condition and require the same final review after any further correction.
    """
    proof = _matching_final_completion_proof(verdict, draft, segments)
    return bool(proof and proof[3] and all(certified_completion_gap(i) for i in verdict.issues))


def _mixed_final_completion_appends(verdict, changes, before, after, segments):
    """Identify preserved criteria for partial salvage while keeping other findings actionable."""
    proof = _matching_final_completion_proof(verdict, after, segments)
    if proof is None or proof[3] or not segments or changes != actual_changes(before, after):
        return set()
    features = 'release_scope.features.'
    changed_siblings = {c['local_key'] for c in changes
                        if c['path'].startswith(features) and c['path'] != _COMPLETION_PATH}
    return {(c['path'], c['local_key']) for c in changes
            if c['local_key'] not in changed_siblings and _append_only_completion_change(c, segments)}


# 교정으로 새로 생긴 오류와 기존 미해결 오류를 구분한다.
def new_change_errors(previous, checked, changes, template, before, after, *, segments=(), strict=False):
    old = {semantic_issue_key(i) for i in previous.issues}
    # 새 감사에서는 해결된 오류와 동일한 경로/번호의 다른 오류가 새로 등장하는 경우도 구별한다.
    # 기존 계약을 사용하는 외부 어댑터에는 기존 오류 키 비교를 유지한다.
    previous_ids = {issue_id(i) for i in previous.issues}
    # A pure append cannot remove an existing criterion. When the final general
    # review passed and the independent audit found only remaining gaps, keep
    # the append as partial progress rather than treating a gap as new damage.
    final_append = (strict and verified_final_completion_gaps(checked, after, segments)
                    and append_only_completion_changes(changes, before, after, segments))
    mixed_appends = (_mixed_final_completion_appends(checked, changes, before, after, segments)
                     if strict else set())
    bad = []
    for issue in checked.issues:
        affected = issue_affects_changes(issue, changes, template, before, after)
        if issue.kind == 'regression':
            bad.append((issue, affected))
        elif (issue_id(issue) not in previous_ids if strict else semantic_issue_key(issue) not in old):
            if affected:
                if not (strict and (
                        final_append
                        or (affected <= mixed_appends and certified_completion_gap(issue))
                        or _preexisting_missing_relation(issue, affected, changes, before, after)
                        or _retained_completion_overlap(issue, previous, checked, changes, before, after, segments, template))):
                    bad.append((issue, affected))
            elif strict and (not issue_locations(issue) or any(t.path not in template.fields and t.path not in template.rows
                                                       for t in issue_locations(issue))):
                # 정확한 대상이 없는 신규 오류가 변경과 무관하다고 단정하지 않는다.
                # 원문 번호와 실제 변경 전후의 인용이 일치하면 해당 변경을 재검토한다.
                refs = set(issue.source_indices)
                overlap = {(c['path'],c['local_key']) for c in changes
                           if refs.intersection(quote_indices([
                               q for f in (c['before'],c['after']) if f for q in f['quotes']], segments))}
                if overlap or issue.kind != 'missing':
                    bad.append((issue, overlap))
    if strict and segments:
        before_ids = {issue_id(i) for i in literal_mutation_issues(before, segments)}
        extra = [i for i in literal_mutation_issues(after, segments) if issue_id(i) not in before_ids]
        extra.extend(lost_literal_deletions(changes, after, segments))
        for issue in extra:
            affected = issue_affects_changes(issue, changes, template, before, after)
            if affected:
                bad.append((issue, affected))
    return bad
