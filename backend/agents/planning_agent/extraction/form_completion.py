"""Preserve literal facts in unambiguous fields of the official TXT form."""
from core.planning_logic import review_segments
from extraction.structured_contracts import StructuredDraft, StructuredField
from storage.template_validator import inline_policy_fields, match_feature_completion_blocks

_FEATURE = 'release_scope.features'
_CONSIDERATIONS = 'policies.open_considerations'
_POLICY_TEXT = {
    '이용 조건 및 권한': 'policies.eligibility_and_permissions',
    '동작 규칙 및 상태 변화': 'policies.behavior_and_state_changes',
}


def preserve_form_policies(draft: StructuredDraft, payload) -> StructuredDraft:
    raw = inline_policy_fields(payload['source_text'])
    populated = {field.path for field in draft.fields}
    additions = [
        StructuredField(path=path, value=raw[label], quotes=[raw[label]])
        for label, path in _POLICY_TEXT.items()
        if path not in populated and payload['fields'].get(path, {}).get('type') == 'text'
        and raw.get(label) and _substantive_policy(raw[label])
    ]
    candidate = draft.model_copy(update={'fields': [*draft.fields, *additions]}) if additions else draft
    return _preserve_consideration(candidate, payload, raw.get('추가 고려 사항'))


def _substantive_policy(value):
    text = ' '.join(value.split()).rstrip('.。').casefold()
    return any(char.isalnum() for char in text) and text not in {
        '없음', '해당 없음', '미정', '추후 결정', 'n/a', 'none', 'tbd'}


def _preserve_consideration(draft: StructuredDraft, payload, value) -> StructuredDraft:
    if payload['fields'].get(_CONSIDERATIONS, {}).get('type') != 'list':
        return draft
    if not value or not _substantive_policy(value) or len(review_segments(value)) != 1:
        return draft
    def normalize(text):
        text = ' '.join(text.split()).rstrip('.。')
        label, separator, content = text.replace('：', ':', 1).partition(':')
        return content.strip() if separator and label.strip() == '추가 고려 사항' else text

    explicit = normalize(value)
    for field in draft.fields:
        values = field.value if isinstance(field.value, list) else [field.value]
        if any(normalize(sentence) == explicit
               for text in [*values, *field.quotes] if isinstance(text, str)
               for sentence in review_segments(text)):
            return draft
    targets = [field for field in draft.fields if field.path == _CONSIDERATIONS]
    if len(targets) > 1:
        return draft
    fields = list(draft.fields)
    if targets:
        target = targets[0]
        if target.local_key is not None or not isinstance(target.value, list):
            return draft
        fields[fields.index(target)] = target.model_copy(update={
            'value': [*target.value, value], 'quotes': [*target.quotes, value]})
    else:
        fields.append(StructuredField(path=_CONSIDERATIONS, value=[value], quotes=[value]))
    return draft.model_copy(update={'fields': fields})


def preserve_form_completion(draft: StructuredDraft, payload) -> StructuredDraft:
    path = f'{_FEATURE}.done_criteria'
    if path not in payload['fields'] or (payload.get('existing') or {}).get('release_scope', {}).get('features'):
        return draft
    features = [f for f in draft.fields if f.path == f'{_FEATURE}.name']
    keys = [f.local_key for f in features]
    if not all(keys) or len(set(keys)) != len(keys) or not all(isinstance(f.value, str) for f in features):
        return draft
    blocks = match_feature_completion_blocks(payload['source_text'], (f.value for f in features))
    if not blocks:
        return draft
    criteria = [f for f in draft.fields if f.path == path]
    if any(f.local_key not in keys for f in criteria) or len({f.local_key for f in criteria}) != len(criteria):
        return draft
    fields = [f for f in draft.fields if f.path != path]
    for feature in features:
        values = blocks[feature.value]
        fields.append(StructuredField(path=path, local_key=feature.local_key, value=values, quotes=values))
    preserved = StructuredDraft(fields=fields)
    preserved._form_completion_preserved = True
    return preserved


def form_completion_review_guidance(payload) -> str:
    if payload.get('formal_completion_verified') is not True:
        return ''
    if payload.get('review_phase') not in ('coverage', 'accuracy', 'recheck', 'combined', 'adjudicate'):
        return ''
    if (payload.get('existing') or {}).get('release_scope', {}).get('features'):
        return ''
    if not matches_form_completion(payload.get('source_text', ''), payload.get('candidate_json') or {}):
        return ''
    return ('\n공식 TXT의 완료 기준 분류에는 다음 규칙을 위의 일반 완료 기준 규칙보다 우선 적용한다. '
            '검증된 공식 TXT의 기능별 완료 기준 블록만 done_criteria의 기준이다. '
            '블록 밖의 권한·예외·정책·데이터 조건은 해당 필드에서 빠짐없이 검토한다. '
            '블록 밖에 있다는 이유로 원문 검증을 생략하거나 완료 기준에 추가하지 않는다.')


def matches_form_completion(source_text, document) -> bool:
    features = document.get('release_scope', {}).get('features', [])
    blocks = match_feature_completion_blocks(source_text, (feature.get('name') for feature in features))
    return bool(blocks) and all(
        feature.get('done_criteria') == blocks[feature['name']] for feature in features
    )
