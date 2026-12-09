"""Gemini 최초 후보에 명시적인 원문 조건과 인용을 보존한다."""
import re
from collections import Counter

from core.planning_logic import review_segments
from core.planning_schema import identity
from extraction.structured_contracts import StructuredDraft, StructuredField


_OPEN = 'policies.open_considerations'
_DATA = 'data_rules.fields'
_VALIDATION = 'data_rules.input_validation'
_UNDECIDED_DECLARATION = re.compile(
    r'(?P<subject>[가-힣A-Za-z0-9]+(?: [가-힣A-Za-z0-9]+)*?)[은는이가] 미정(?:이다|입니다)?[.。]?'
)
_COMPOUND_DECISION = re.compile(
    r'지만|이거나|(?:^| )(?:단|만약|만일|다만|그러나|조건부|또는|혹은|그리고|예시)(?: |$)'
    r'|(?:할|일|될|있는|없는|하는|한) (?:때|경우)|(?:면|며|하고|되고|하여|되어|한다면)(?: |$)'
)
_FORM_DATA_ROW = re.compile(r'(?m)^[ \t]*데이터 항목[ \t]*[:：][ \t]*(?P<name>[^\r\n]+)')
_FORM_BOUNDARY = re.compile(r'(?m)^[ \t]*(?:\[[^\]\r\n]+\]|데이터 항목[ \t]*[:：])')
_FORM_REQUIRED = re.compile(r'(?m)^[ \t]*필수 여부[ \t]*[:：][ \t]*(?P<value>[^\r\n]+)')
_CONDITIONAL_REQUIRED = re.compile(
    r'(?P<condition>[가-힣A-Za-z0-9][가-힣A-Za-z0-9 \t()/·-]*?(?: 시| 때| 경우))(?:에?만)?'
    r'[ \t]+필수(?:이다|입니다)?[.。]?'
)


# 원문에서 명시적으로 미정인 대상을 찾는다.
def explicit_undecided_subject(sentence):
    match = _UNDECIDED_DECLARATION.fullmatch(sentence)
    if match and not _COMPOUND_DECISION.search(sentence):
        return identity(match['subject'])
    return None


def _restore_undecided(draft, source, previous_notes):
    open_fields = [field for field in draft.fields if field.path == _OPEN]
    if len(open_fields) > 1 or any(not isinstance(field.value, list) for field in open_fields):
        return draft.fields, 0
    seen = set(filter(None, map(explicit_undecided_subject, previous_notes)))
    for field in draft.fields:
        values = field.value if isinstance(field.value, list) else [field.value]
        for value in values:
            if isinstance(value, str):
                seen.update(filter(None, map(explicit_undecided_subject, review_segments(value))))
    additions = []
    for sentence in review_segments(source):
        subject = explicit_undecided_subject(sentence)
        if subject and subject not in seen:
            seen.add(subject)
            additions.append(sentence)
    if not additions:
        return draft.fields, 0
    if not open_fields:
        mode = 'append' if previous_notes else 'set'
        return [*draft.fields, StructuredField(path=_OPEN, mode=mode, value=additions, quotes=additions)], len(additions)
    existing = open_fields[0]
    extended = existing.model_copy(update={
        'value': [*existing.value, *additions],
        'quotes': list(dict.fromkeys([*existing.quotes, *additions])),
    })
    return [extended if field is existing else field for field in draft.fields], len(additions)


def _conditional_form_rows(source):
    rows = list(_FORM_DATA_ROW.finditer(source))
    counts = Counter(identity(row['name']) for row in rows)
    for row in rows:
        name = identity(row['name'])
        if not name or counts[name] != 1:
            continue
        boundary = _FORM_BOUNDARY.search(source, row.end())
        body = source[row.end():boundary.start() if boundary else len(source)]
        markers = list(_FORM_REQUIRED.finditer(body))
        if len(markers) != 1:
            continue
        match = _CONDITIONAL_REQUIRED.fullmatch(markers[0]['value'].strip())
        if match:
            yield name, row['name'].strip(), match['condition'], [row.group().strip(), markers[0].group().strip()]


def _restore_conditional(fields, source, previous_validation):
    validations = [field for field in fields if field.path == _VALIDATION]
    if len(validations) > 1 or any(not isinstance(field.value, str) for field in validations):
        return fields, 0
    names = [field for field in fields if field.path == f'{_DATA}.name'
             and field.local_key and isinstance(field.value, str)]
    counts = Counter(identity(field.value) for field in names)
    keys = {identity(field.value): field.local_key for field in names}
    found = {name: (label, condition, quotes) for name, label, condition, quotes in _conditional_form_rows(source)
             if counts[name] == 1}
    if not found:
        return fields, 0
    conditional_keys = {keys[name] for name in found}
    updated = [field for field in fields
               if field.path != f'{_DATA}.required' or field.local_key not in conditional_keys]
    existing = validations[0] if validations else None
    sentences = [existing.value] if existing else []
    evidence = list(existing.quotes) if existing else []
    known = {sentence.strip(' .。') for text in [*sentences, previous_validation or '']
             for sentence in review_segments(text)}
    for label, condition, quotes in found.values():
        rule = f'{condition} {label} 항목 필수'
        name = re.escape(label)
        when = re.escape(condition)
        equivalent = re.compile(
            rf'(?:{name}(?:은|는|이|가|\s*[:：])?\s+{when}'
            rf'|{when}\s+{name}(?:\s+항목)?(?:은|는|이|가)?)'
            r'\s+필수(?:이다|입니다|다)?'
        )
        if not any(equivalent.fullmatch(sentence) for sentence in known):
            sentences.append(rule)
            evidence.extend(quotes)
    if sentences and (not existing or len(sentences) > 1):
        value = '\n'.join(sentences)
        quotes = list(dict.fromkeys(evidence))
        if existing:
            replacement = existing.model_copy(update={'value': value, 'quotes': quotes})
            updated = [replacement if field is existing else field for field in updated]
        else:
            mode = 'append' if previous_validation else 'set'
            updated.append(StructuredField(path=_VALIDATION, mode=mode, value=value, quotes=quotes))
    return updated, len(found)


# 추출 초안에 빠진 원문의 명시적 제한을 보존한다.
def preserve_explicit_constraints(draft, payload, *, trace=None):
    source = payload['source_text']
    allowed = payload['fields']
    previous = payload.get('existing', {})
    fields = draft.fields
    undecided = conditional = 0
    if _OPEN in allowed:
        previous_notes = (previous.get('policies') or {}).get('open_considerations') or []
        fields, undecided = _restore_undecided(draft, source, previous_notes)
    if _VALIDATION in allowed and f'{_DATA}.required' in allowed:
        previous_validation = (previous.get('data_rules') or {}).get('input_validation')
        fields, conditional = _restore_conditional(fields, source, previous_validation)
    if not undecided and not conditional:
        return draft
    if trace:
        trace('gemini_source_constraints_preserved', {
            'undecided_added': undecided, 'conditional_fields': conditional,
        })
    return StructuredDraft(fields=fields)
