"""Narrow, source-backed proofs for explicit form facts. No model/provider special cases.

Only complete validated forms and exact, unambiguous statements are eligible.
Unrecognized wording is left to the ordinary semantic review, never assumed true.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

from core.planning_logic import review_segments
from core.planning_schema import CoverageTarget, row_matches
from extraction.semantic_references import candidate_aliases, literal, read_cells, read_source_indices
from extraction.structured_contracts import SemanticIssue, SemanticTarget, issue_locations, issue_id
from storage.template_validator import validate_template

_DATA = 'data_rules.fields'
_FEATURE = 'release_scope.features'
_CRITERIA = _FEATURE + '.done_criteria'
_EXCEPTION = 'policies.exceptions'
_EXCEPTION_FIELDS = {
    '발생 상황': 'condition',
    '시스템 처리': 'system_response',
    '사용자 안내': 'user_guidance',
    '복구 방법': 'recovery',
}


@dataclass(frozen=True)
class Entry:
    label: str
    value: str
    ref: int


@dataclass(frozen=True)
class FormEvidence:
    data: tuple[tuple[Entry, ...], ...]
    features: tuple[tuple[Entry, ...], ...]
    screens: tuple[tuple[Entry, ...], ...]
    data_lines: tuple[tuple[int, str], ...]
    exceptions: tuple[tuple[Entry, ...], ...]


def _form_evidence(window, segments):
    """Read only exact labeled blocks of the existing, validated input form."""
    try:
        validate_template(window)
    except (ValueError, OSError):
        return None
    lines = window.strip().splitlines()
    parts = [review_segments(line) for line in lines]
    if [p for line in parts for p in line] != list(segments):
        return None
    groups = {'[03 주요 기능 및 출시 범위]': ('기능명', []),
              '[04 사용자 흐름 및 화면 구성]': ('화면', []),
              '[05 기능 정책 및 예외 처리]': ('발생 상황', []),
              '[06 데이터 요소 및 처리 규칙]': ('데이터 항목', [])}
    section = None
    current = None
    last_label = None
    data_lines = []
    offset = 0
    for line, items in zip(lines, parts):
        n = offset
        offset += len(items)
        stripped = line.strip()
        if not stripped:
            continue
        if not line[0].isspace() and re.fullmatch(r'\[[^\]]+\]', stripped):
            section = stripped
            current = None
            last_label = None
            continue
        if section not in groups:
            continue
        if section == '[06 데이터 요소 및 처리 규칙]':
            data_lines.extend((n + j, p) for j, p in enumerate(items))
        first, blocks = groups[section]
        label = re.fullmatch(r'([^:：\[\]\r\n]+?)\s*[:：](.*)', line) if not line[0].isspace() else None
        if label:
            key, value = label.group(1).strip(), label.group(2).strip()
            if key == first:
                current = []
                blocks.append(current)
            elif key in {'제외할 범위', '디자인 링크', '추가 고려 사항', '저장 및 관리 규칙', '입력·검증 규칙', '오류 및 데이터 무결성 처리'}:
                current = None
            last_label = key
            if current is not None:
                if len(items) == 1:
                    current.append(Entry(key, value, n))
                elif first == '발생 상황':
                    current.append(Entry(key, '', n))
        elif current is not None and last_label == '완료 기준' and len(items) == 1 and stripped.startswith('- '):
            current.append(Entry('완료 기준 문장', stripped[2:].strip(), n))
        elif current is not None and (first == '발생 상황'
                or last_label in {'데이터 항목', '필수 여부', '관련 기능', '입력 항목', '출처'}):
            # A continuation could add qualifications. Do not treat the preceding line as complete.
            current.append(Entry(last_label, '', n))
    return FormEvidence(tuple(map(tuple, groups['[06 데이터 요소 및 처리 규칙]'][1])),
                        tuple(map(tuple, groups['[03 주요 기능 및 출시 범위]'][1])),
                        tuple(map(tuple, groups['[04 사용자 흐름 및 화면 구성]'][1])), tuple(data_lines),
                        tuple(map(tuple, groups['[05 기능 정책 및 예외 처리]'][1])))


def _one(block, label):
    entries = [e for e in block if e.label == label]
    return entries[0] if len(entries) == 1 and entries[0].value else None


def _named(blocks, label, name):
    matches = [b for b in blocks if (e := _one(b, label)) and e.value == name]
    return matches[0] if len(matches) == 1 else None


def _names(value):
    # Exact list names, not fuzzy substring or a guessed synonym.
    return tuple(s.strip() for s in re.split(r'\s*[,，]\s*|\s+및\s+|\s+and\s+', value) if s.strip())


def _cell(path, row, template, state, aliases):
    cells = read_cells(CoverageTarget(path=path, item=row), template, state, aliases)
    return next(iter(cells.values())) if len(cells) == 1 else None


def _cites(path, row, ref, template, state, aliases, segments):
    return ref in read_source_indices([CoverageTarget(path=path, item=row)], template, state, aliases, segments)


def disproved_exception_completion_findings(issues, window, segments, template, draft, state):
    """Prove that cited facts already occupy an exact, linked official exception row."""
    candidates = [i for i in issues if i.kind == 'classification' and i.source_indices and len(i.targets) == 1
                  and i.targets[0].path == _CRITERIA and i.targets[0].action == 'upsert']
    if not candidates:
        return []
    from extraction.form_completion import matches_form_completion
    if not matches_form_completion(window, template.export(state)):
        return []
    form = _form_evidence(window, segments)
    if form is None:
        return []
    aliases = candidate_aliases(draft, state)
    refs_by_feature = {}
    for block in form.exceptions:
        entries = {leaf: _one(block, label) for label, leaf in _EXCEPTION_FIELDS.items()}
        related = _one(block, '관련 기능')
        if not all(entries.values()) or not related:
            continue
        condition = entries['condition']
        rows = row_matches(state, _EXCEPTION, condition.value, aliases)
        if len(rows) != 1 or _named(form.exceptions, '발생 상황', condition.value) is None:
            continue
        row = next(iter(rows))
        feature_names = _names(related.value)
        feature_rows = [row_matches(state, _FEATURE, name, aliases) for name in feature_names]
        if not feature_rows or not all(len(rows) == 1 for rows in feature_rows):
            continue
        features = set().union(*feature_rows)
        public_ids = {state.public_ids.get(feature) for feature in features}
        if len(features) != len(feature_names) or None in public_ids:
            continue
        entries['related_features'] = related
        for leaf, entry in entries.items():
            path = f'{_EXCEPTION}.{leaf}'
            cell = _cell(path, row, template, state, aliases)
            if cell is None or not any(segments[entry.ref] in review_segments(evidence.quote)
                                       for evidence in cell.evidence):
                break
            if leaf == 'related_features':
                if not isinstance(cell.value, list) or set(cell.value) != public_ids:
                    break
            elif cell.value != entry.value:
                break
        else:
            for feature in features:
                refs_by_feature.setdefault(feature, set()).update(e.ref for e in entries.values())
    disproved = []
    for issue in candidates:
        rows = row_matches(state, _FEATURE, issue.targets[0].local_key or '', aliases)
        if len(rows) == 1 and set(issue.source_indices) <= refs_by_feature.get(next(iter(rows)), set()):
            disproved.append(issue)
    return disproved


def conditional_required_proof(issue, window, segments, template, draft, state):
    """Prove a conditional-required fact via an unchanged exact criterion, not a bool.

    Required is intentionally unset for conditional data. Only the precise data row,
    its explicitly linked feature and a source-backed existing criterion are accepted.
    The returned proof contains source references and actual row identities.
    """
    locations = issue_locations(issue)
    if (issue.kind != 'missing' or len(locations) != 1 or len(set(issue.source_indices)) != 1
            or locations[0].path != _DATA + '.required' or locations[0].action != 'upsert'
            or not locations[0].local_key):
        return None
    refs = set(issue.source_indices)
    form = _form_evidence(window, segments)
    if form is None:
        return None
    aliases = candidate_aliases(draft, state)
    matches = row_matches(state, _DATA, locations[0].local_key, aliases)
    if len(matches) != 1:
        return None
    rid = next(iter(matches))
    name = state.rows[rid].label
    block = _named(form.data, '데이터 항목', name)
    if block is None:
        return None
    required, identity, linked = (_one(block, label) for label in ('필수 여부', '데이터 항목', '관련 기능'))
    if not required or not identity or not linked or refs != {required.ref}:
        return None
    cond = re.fullmatch(r'([가-힣]{1,20})\s+시\s+필수(?:이다)?[.]?', required.value)
    if not cond:
        return None
    # No silently reinterpreting an existing true/false decision.
    existing = state.cells.get(_DATA + '.required@' + rid)
    if existing is not None and existing.value is not None:
        return None
    if not _cites(_DATA + '.name', rid, identity.ref, template, state, aliases, segments):
        return None
    links = _cell(_DATA + '.related_features', rid, template, state, aliases)
    if not links or not isinstance(links.value, list) or not _cites(_DATA + '.related_features', rid, linked.ref, template, state, aliases, segments):
        return None
    action = literal(cond.group(1))
    patterns = [re.escape(literal(name)) + r'(?:을|를)입력한경우에만' + re.escape(action) + r'할수있다',
                re.escape(action) + r'시' + re.escape(literal(name)) + r'(?:이|가|은|는)필수(?:이다)?']
    for feature in _names(linked.value):
        fblock = _named(form.features, '기능명', feature)
        fids = row_matches(state, _FEATURE, feature, aliases)
        if fblock is None or len(fids) != 1:
            continue
        fid = next(iter(fids))
        if state.public_ids.get(fid) not in links.value and fid not in links.value:
            continue
        cell = _cell(_CRITERIA, fid, template, state, aliases)
        feature_identity = _one(fblock, '기능명')
        if not cell or not isinstance(cell.value, list) or not _cites(_FEATURE + '.name', fid, feature_identity.ref, template, state, aliases, segments):
            continue
        for criterion in fblock:
            if criterion.label not in ('완료 기준 문장', '완료 기준') or not criterion.value:
                continue
            text = literal(criterion.value)
            if not any(re.fullmatch(pattern, text) for pattern in patterns):
                continue
            if not any(isinstance(v, str) and literal(v) == text for v in cell.value):
                continue
            # Require the entire exact criterion in the actual evidence, not just a shared word.
            if not any(literal(e.quote.lstrip('- ')) == text for e in cell.evidence):
                continue
            if not _cites(_CRITERIA, fid, criterion.ref, template, state, aliases, segments):
                continue
            return (rid, name, required.ref, fid, feature, criterion.ref, text)
    return None


def automatic_input_issues(draft, window, segments):
    """Detect only explicit contradictions between mandatory user-entry lists and
    source-declared system-acquired, non-editable data in the same feature.

    No assumption that 'required data' means 'user input'; unclear cases stay with
    the ordinary reviewer. No hard-coded domain or field names.
    """
    form = _form_evidence(window, segments)
    if form is None:
        return []
    feature_names = {f.local_key: f.value for f in draft.fields if f.path == _FEATURE + '.name' and isinstance(f.value, str)}
    auto = {}
    for block in form.data:
        name, source, related = (_one(block, label) for label in ('데이터 항목', '출처', '관련 기능'))
        if not name or not source or not related:
            continue
        n = literal(name.value)
        pattern = (re.escape(n) + r'(?:은|는|이|가)[가-힣a-z0-9]+에서(?:자동으로)?가져오며'
                   r'[가-힣a-z0-9]*직접(?:변경|입력)할수없다')
        matched = [ref for ref, line in form.data_lines if re.fullmatch(pattern, literal(line))]
        if len(matched) == 1:
            auto[name.value] = (name, source, related, matched[0])
    if not auto:
        return []
    screens = {}
    for block in form.screens:
        related, inputs = (_one(block, label) for label in ('관련 기능', '입력 항목'))
        if related and inputs:
            for feature in _names(related.value):
                screens.setdefault(feature, []).append((set(_names(inputs.value)), inputs.ref))
    issues = []
    for field in draft.fields:
        feature = feature_names.get(field.local_key)
        if field.path != _CRITERIA or not isinstance(field.value, list) or not feature or feature not in screens:
            continue
        for sentence in field.value:
            # Exact enumerated statement; do not interpret '필수 데이터', API input or
            # conditional/negated/free-form statements as mandatory user entry.
            match = re.fullmatch(r'(.+?)(?:은|는|이|가)\s+(?:(?:사용자|직접)\s+)?필수\s+입력\s+항목(?:이다|입니다)[.]?', sentence.strip())
            if not match:
                continue
            names = _names(match.group(1))
            if len(set(names)) != len(names):
                continue
            for name in set(names) & auto.keys():
                identity, source, related, ref = auto[name]
                if feature not in _names(related.value):
                    continue
                other = set(names) - {name}
                if not other or any(name in items for items, _ in screens[feature]):
                    continue
                proof_screens = [idx for items, idx in screens[feature] if other <= items]
                if not proof_screens:
                    continue
                issues.append(SemanticIssue(kind='distorted',
                    description=f'시스템에서 취득하며 직접 변경할 수 없는 데이터 {name!r}을 사용자 필수 입력 목록에 추가함: {sentence}',
                    source_indices=sorted({identity.ref, source.ref, related.ref, ref, *proof_screens}),
                    targets=[SemanticTarget(path=field.path, local_key=field.local_key, action='upsert')]))
    return issues


def new_automatic_input_issues(before, after, window, segments):
    old = {issue_id(i) for i in automatic_input_issues(before, window, segments)}
    return [i for i in automatic_input_issues(after, window, segments) if issue_id(i) not in old]


_DATA_LINK = _DATA + '.related_features'
_DATA_REQUIRED = _DATA + '.required'


def _row_quote(window, segments, first_ref, last_ref):
    start = re.search(r'(?m)^' + re.escape(segments[first_ref]) + r'(?=\r?$)', window)
    if start is None or last_ref <= first_ref:
        return None
    tail = re.search(r'(?m)^' + re.escape(segments[last_ref]) + r'(?=\r?$)', window[start.end():])
    if tail is None:
        return None
    quote = window[start.start():start.end() + tail.end()]
    return quote if review_segments(quote) == list(segments[first_ref:last_ref + 1]) else None


def preserve_explicit_data_required(draft, window, segments):
    """Fill only missing booleans from a uniquely identified official data row."""
    from extraction.structured_contracts import StructuredField

    form = _form_evidence(window, segments)
    if form is None:
        return draft
    names = {}
    for field in draft.fields:
        if field.path == _DATA + '.name' and isinstance(field.value, str):
            names.setdefault(field.value, []).append(field.local_key)
    occupied = {field.local_key for field in draft.fields if field.path == _DATA_REQUIRED}
    values = {'필수': True, '선택': False}
    additions = []
    for block in form.data:
        name, required = (_one(block, label) for label in ('데이터 항목', '필수 여부'))
        if not name or not required or required.value not in values or _named(form.data, '데이터 항목', name.value) is None:
            continue
        keys = names.get(name.value, [])
        if len(keys) != 1 or not keys[0] or keys[0] in occupied:
            continue
        quote = _row_quote(window, segments, name.ref, required.ref)
        if quote:
            additions.append(StructuredField(path=_DATA_REQUIRED, local_key=keys[0],
                              value=values[required.value], quotes=[quote]))
    return draft.model_copy(update={'fields': [*draft.fields, *additions]}) if additions else draft


def preserve_conditional_data_purpose(draft, window, segments):
    """Keep an explicit row-local condition readable while required remains nullable."""
    form = _form_evidence(window, segments)
    if form is None:
        return draft
    names = {}
    for field in draft.fields:
        if field.path == _DATA + '.name' and isinstance(field.value, str):
            names.setdefault(field.value, []).append(field.local_key)
    fields = list(draft.fields)
    for block in form.data:
        name, required = (_one(block, label) for label in ('데이터 항목', '필수 여부'))
        if not name or not required or not re.fullmatch(r'[가-힣 ]+\s+시\s+필수(?:이다)?\.?', required.value):
            continue
        keys = names.get(name.value, [])
        if len(keys) != 1 or not keys[0] or _named(form.data, '데이터 항목', name.value) is None:
            continue
        key = keys[0]
        if any(f.path == _DATA_REQUIRED and f.local_key == key and f.value is not None for f in fields):
            continue
        purposes = [f for f in fields if f.path == _DATA + '.purpose' and f.local_key == key]
        if len(purposes) != 1 or not isinstance(purposes[0].value, str) or '필수' in purposes[0].value:
            continue
        row_quote = _row_quote(window, segments, name.ref, required.ref)
        if row_quote:
            purpose = purposes[0]
            sentence = required.value.rstrip('.') + '.'
            prior = purpose.value.rstrip()
            separator = ' ' if prior.endswith(('.', '。', '!', '?')) else '. '
            fields[fields.index(purpose)] = purpose.model_copy(update={
                'value': prior + separator + sentence, 'quotes': [*purpose.quotes, row_quote]})
    return draft if fields == draft.fields else draft.model_copy(update={'fields': fields})


def explicit_data_links(draft, window, segments):
    """Return exact row-local link declarations from the current complete form."""
    form = _form_evidence(window, segments)
    if form is None:
        return {}
    names = {}
    for field in draft.fields:
        if field.path in (_DATA + '.name', _FEATURE + '.name') and isinstance(field.value, str):
            names.setdefault((field.path, field.value), []).append(field.local_key)
    links = {}
    for block in form.data:
        name, related = (_one(block, label) for label in ('데이터 항목', '관련 기능'))
        if not name or not related or _named(form.data, '데이터 항목', name.value) is None:
            continue
        data_keys = names.get((_DATA + '.name', name.value), [])
        features = _names(related.value)
        feature_keys = [names.get((_FEATURE + '.name', feature), []) for feature in features]
        if len(data_keys) != 1 or not features or len(set(features)) != len(features):
            continue
        if any(len(keys) != 1 or not keys[0] or _named(form.features, '기능명', feature) is None
               for feature, keys in zip(features, feature_keys)):
            continue
        # The same relation text can occur in different rows or sections.
        # Anchor the persisted quote in the entire labeled row prefix.
        quote = _row_quote(window, segments, name.ref, related.ref)
        if quote is None:
            continue
        links[data_keys[0]] = (tuple(keys[0] for keys in feature_keys), related.ref, quote)
    return links


def apply_explicit_data_links(draft, links):
    """Materialize each declaration with its own quote before semantic review."""
    from extraction.structured_contracts import StructuredField

    replacements = {key: StructuredField(path=_DATA_LINK, local_key=key, feature_keys=list(keys), quotes=[quote])
                    for key, (keys, _, quote) in links.items()}
    fields = [replacements.pop(f.local_key, f) if f.path == _DATA_LINK else f for f in draft.fields]
    fields.extend(replacements.values())
    return draft.model_copy(update={'fields': fields})


def changed_explicit_data_links(before, after, links):
    """Report loss or mutation of an exact declaration on a protected row."""
    def fields(draft):
        return {f.local_key: f for f in draft.fields if f.path == _DATA_LINK}

    original, proposed = fields(before), fields(after)
    identity_paths = {_DATA + '.name', _FEATURE + '.name'}
    original_names = {(f.path, f.local_key): f.value for f in before.fields if f.path in identity_paths}
    proposed_names = {(f.path, f.local_key): f.value for f in after.fields if f.path in identity_paths}
    changed = set()
    for key, (keys, _, quote) in links.items():
        expected = set(keys)
        old, new = original.get(key), proposed.get(key)
        if old and set(old.feature_keys) == expected and quote in old.quotes:
            if not new or set(new.feature_keys) != expected or quote not in new.quotes:
                changed.add((_DATA_LINK, key))
            identities = [(_DATA + '.name', key), *((_FEATURE + '.name', fid) for fid in keys)]
            changed.update(t for t in identities if original_names.get(t) != proposed_names.get(t))
    return sorted(changed)


def disproved_link_finding(issue, draft, state, links):
    """A finding scoped solely to an exact, already represented relation is disproved."""
    locations = issue_locations(issue)
    if (issue.kind != 'relation' or len(locations) != 1
            or locations[0].path != _DATA_LINK or locations[0].action != 'upsert'):
        return False
    marker = re.search(r'missing_feature_refs:\s*(\[.*\])\s*$', issue.description)
    if marker is None:
        return False
    try:
        claimed = json.loads(marker.group(1))
    except ValueError:
        return False
    aliases = candidate_aliases(draft, state)
    if (not isinstance(claimed, list) or not claimed
            or any(not isinstance(key, str) or len(row_matches(state, _FEATURE, key, aliases)) != 1
                   for key in claimed)):
        return False
    rows = row_matches(state, _DATA, locations[0].local_key, aliases)
    if len(rows) != 1:
        return False
    row = state.rows[next(iter(rows))]
    matched = [(f.local_key, links[f.local_key]) for f in draft.fields
               if f.path == _DATA + '.name' and f.value == row.label and f.local_key in links]
    if len(matched) != 1:
        return False
    key, (keys, _, quote) = matched[0]
    return any(f.path == _DATA_LINK and f.local_key == key and set(f.feature_keys) == set(keys)
               and quote in f.quotes for f in draft.fields)


def exact_completion_quote(fact, segments):
    """Use a complete audited source segment as literal evidence of its contents."""
    ref = fact['source_ref']
    if fact['disposition'] != 'required' or not 0 <= ref < len(segments):
        return None
    sentence = segments[ref].strip()
    if sentence and any(q.strip() == sentence for q in fact['quotes']):
        return sentence
    return None
