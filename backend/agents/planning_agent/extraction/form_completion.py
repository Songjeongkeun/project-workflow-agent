# 검증된 최초 TXT 양식에서 명확하게 지정된 원문 값을 보존한다.
import re

from core.planning_logic import review_segments
from extraction.structured_contracts import StructuredDraft, StructuredField
from storage.template_validator import inline_initial_fields, match_feature_completion_blocks

_FEATURE = 'release_scope.features'
_CONSIDERATIONS = 'policies.open_considerations'
_BEHAVIOR = 'policies.behavior_and_state_changes'
_STORAGE = 'data_rules.storage_and_management'
_POLICY_TEXT = {
    '이용 조건 및 권한': 'policies.eligibility_and_permissions',
    '동작 규칙 및 상태 변화': _BEHAVIOR,
}
_RELEASE_LISTS = {
    '제외할 범위': 'release_scope.out_of_scope',
    '지원 플랫폼': 'release_scope.supported_platforms',
}
_LIST_ITEM = re.compile(r'[\w]+(?:[ \t-]+[\w]+)*')
_QUALIFIED_LIST = re.compile(r'미정|검토|보류|추후|예시|예정|가능하면|조건부|'
                             r'(?:^|\s)(?:및|또는|외|일부|모두|제외|지원)(?:\s|$)|'
                             r'(?:하고|하며|한다|이다|경우|않음|만)$')
_OPERATING_UNIT = re.compile(r'[^.!?。！？]+\s+단위로\s+(?:관리|기록|집계|처리|계산)한다[.。]?')
_TENTATIVE_UNIT = re.compile(r'미정|검토|보류|후보|추후|예시|예를\s*들|권장|가능하면|선택|제안|아니라|잠정|임시|또는')


# 공식 입력 양식의 확정 정책을 보존하고 근거가 있는 중복 표현을 정리한다.
def preserve_form_policies(draft: StructuredDraft, payload) -> StructuredDraft:
    raw = inline_initial_fields(payload['source_text'])
    populated = {field.path for field in draft.fields}
    additions = [
        StructuredField(path=path, value=raw[label], quotes=[raw[label]])
        for label, path in _POLICY_TEXT.items()
        if path not in populated and payload['fields'].get(path, {}).get('type') == 'text'
        and raw.get(label) and _substantive_policy(raw[label])
    ]
    for label, path in _RELEASE_LISTS.items():
        if path in populated or payload['fields'].get(path, {}).get('type') != 'list' or label not in raw:
            continue
        items = [item.strip() for item in re.split('[,，]', raw[label])]
        if all(_LIST_ITEM.fullmatch(item) and _substantive_policy(item)
               and not _QUALIFIED_LIST.search(item) for item in items):
            additions.append(StructuredField(path=path, value=list(dict.fromkeys(items)), quotes=[raw[label]]))
    candidate = draft.model_copy(update={'fields': [*draft.fields, *additions]}) if additions else draft
    candidate = _preserve_consideration(candidate, payload, raw.get('추가 고려 사항'))
    has_policy_text = any(label in raw for label in (*_POLICY_TEXT, '추가 고려 사항'))
    if has_policy_text:
        candidate = _remove_repeated_pending_policy(candidate)
    if raw.get('저장 및 관리 규칙'):
        candidate = _remove_repeated_storage_policy(candidate, raw['저장 및 관리 규칙'])
    return candidate


# 문장이 공란이나 미정이 아닌 실제 정책 내용인지 확인한다.
def _substantive_policy(value):
    text = ' '.join(value.split()).rstrip('.。').casefold()
    return any(char.isalnum() for char in text) and text not in {
        '없음', '해당 없음', '미정', '추후 결정', 'n/a', 'none', 'tbd'}


# 추가 고려 사항을 비교하기 쉬운 문장으로 정리한다.
def _normalize_consideration(text):
    text = ' '.join(text.split()).rstrip('.。')
    label, separator, content = text.replace('：', ':', 1).partition(':')
    return content.strip() if separator and label.strip() == '추가 고려 사항' else text


# 중복 저장된 미정 정책을 정리한다.
def _remove_repeated_pending_policy(draft):
    behavior = [f for f in draft.fields if f.path == _BEHAVIOR and f.local_key is None]
    considerations = [f for f in draft.fields if f.path == _CONSIDERATIONS and f.local_key is None]
    if len(behavior) != 1 or len(considerations) != 1:
        return draft
    policy, pending = behavior[0], considerations[0]
    if not isinstance(policy.value, str) or not isinstance(pending.value, list):
        return draft
    cited = {_normalize_consideration(q) for q in pending.quotes}
    repeated = {_normalize_consideration(item) for item in pending.value}
    repeated = {item for item in repeated & cited if item.endswith('미정이다')}
    if not repeated:
        return draft

    return _remove_policy_sentences(draft, policy, lambda s: _normalize_consideration(s) in repeated)


# 지정된 중복 정책 문장과 근거를 정리한다.
def _remove_policy_sentences(draft, policy, redundant):
    lines = []
    for line in policy.value.splitlines(keepends=True):
        sentences = review_segments(line)
        remaining = [s for s in sentences if not redundant(s)]
        if remaining == sentences:
            lines.append(line)
        elif remaining:
            lines.append(' '.join(remaining) + line[len(line.rstrip('\r\n')):])
    value = ''.join(lines)
    if not value.strip() or value == policy.value:
        return draft
    quotes = [q for q in policy.quotes if not redundant(q)]
    if not quotes:
        return draft
    updated = policy.model_copy(update={'value': value.strip(), 'quotes': quotes})
    return draft.model_copy(update={'fields': [updated if f is policy else f for f in draft.fields]})


# 중복된 보관 정책을 원문과 비교해 정리한다.
def _remove_repeated_storage_policy(draft, source_value):
    policies = [f for f in draft.fields if f.path == _BEHAVIOR and f.local_key is None]
    storage = [f for f in draft.fields if f.path == _STORAGE and f.local_key is None]
    if len(policies) != 1 or len(storage) != 1:
        return draft
    policy, destination = policies[0], storage[0]
    if not isinstance(policy.value, str) or not isinstance(destination.value, str):
        return draft

    # 보관 정책의 항목명과 공백 및 끝 문장부호를 정리한다.
    def normalize(text):
        text = re.sub(r'^저장 및 관리 규칙\s*[:：]\s*', '', text.strip())
        return ' '.join(text.split()).rstrip('.。')

    cited = {normalize(s) for q in destination.quotes for s in review_segments(q)}
    present = {normalize(s) for s in review_segments(destination.value)}
    confirmed = {normalize(s) for s in review_segments(source_value)} & cited & present
    if not confirmed:
        return draft

    # 기존 정책이 중복된 보관 문장인지 확인한다.
    def redundant(sentence):
        text = normalize(sentence)
        parts = re.split(r'하(?:며|고),\s+', text)
        return text in confirmed or (len(parts) > 1 and parts[-1] in confirmed
                                     and all(part + '한다' in confirmed for part in parts[:-1]))

    return _remove_policy_sentences(draft, policy, redundant)


# 명시적으로 확정한 처리 단위를 원문 근거와 함께 운영 규칙에 옮긴다.
def _preserve_operating_unit(draft, value):
    explicit = _normalize_consideration(value)
    targets = [field for field in draft.fields if field.path in {_BEHAVIOR, _CONSIDERATIONS}]
    behavior = [field for field in targets if field.path == _BEHAVIOR]
    considerations = [field for field in targets if field.path == _CONSIDERATIONS]
    if len(behavior) > 1 or len(considerations) > 1:
        return draft

    fields = list(draft.fields)
    if considerations:
        field = considerations[0]
        if field.local_key is not None or not isinstance(field.value, list):
            return draft
        remaining = [item for item in field.value if _normalize_consideration(item) != explicit]
        quotes = [quote for quote in field.quotes if _normalize_consideration(quote) != explicit]
        if len(remaining) < len(field.value):
            if remaining and not quotes:
                return draft
            if remaining:
                fields[fields.index(field)] = field.model_copy(update={'value': remaining, 'quotes': quotes})
            else:
                fields.remove(field)
        elif len(quotes) < len(field.quotes):
            # 인용이 같다는 이유만으로 삭제할 재서술 항목을 특정할 수 없다.
            return draft

    # 연결 어미 앞부분이 하나의 완결된 규칙과 같은 의미를 나타낼 수 있다.
    conjunctive = re.compile(re.escape(explicit.removesuffix('한다')) + r'하(?:며|고)(?:\s*,\s*|\s+)\S')
    for field in fields:
        if field.path not in {_BEHAVIOR, 'data_rules.fields.format_and_structure'}:
            continue
        text = [field.value] if isinstance(field.value, str) else []
        if text and field.path == 'data_rules.fields.format_and_structure' and '단위' in field.value:
            text.extend(field.quotes)
        sentences = (_normalize_consideration(sentence) for part in text for sentence in review_segments(part))
        if any(sentence == explicit or (field.path == _BEHAVIOR and conjunctive.match(sentence))
               for sentence in sentences):
            return draft if fields == draft.fields else draft.model_copy(update={'fields': fields})

    if behavior:
        field = behavior[0]
        if field.local_key is not None or not isinstance(field.value, str):
            return draft
        fields[fields.index(field)] = field.model_copy(update={
            'value': f'{field.value}\n{value}', 'quotes': list(dict.fromkeys([*field.quotes, value]))})
    else:
        fields.append(StructuredField(path=_BEHAVIOR, value=value, quotes=[value]))
    return draft.model_copy(update={'fields': fields})


# 원문의 추가 고려 사항이 초안에서 손실되지 않도록 보존한다.
def _preserve_consideration(draft: StructuredDraft, payload, value) -> StructuredDraft:
    if payload['fields'].get(_CONSIDERATIONS, {}).get('type') != 'list':
        return draft
    if not value or not _substantive_policy(value) or len(review_segments(value)) != 1:
        return draft
    if (payload['fields'].get(_BEHAVIOR, {}).get('type') == 'text'
            and _OPERATING_UNIT.fullmatch(' '.join(value.split())) and not _TENTATIVE_UNIT.search(value)):
        return _preserve_operating_unit(draft, value)

    explicit = _normalize_consideration(value)
    for field in draft.fields:
        values = field.value if isinstance(field.value, list) else [field.value]
        if any(_normalize_consideration(sentence) == explicit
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


# 공식 입력 양식의 명시적 완료 기준을 초안에 보존한다.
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


# 양식 검증 결과에 맞는 완료 기준 검토 지침을 반환한다.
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


# 원문과 후보의 기능별 완료 기준이 일치하는지 확인한다.
def matches_form_completion(source_text, document) -> bool:
    features = document.get('release_scope', {}).get('features', [])
    blocks = match_feature_completion_blocks(source_text, (feature.get('name') for feature in features))
    return bool(blocks) and all(
        feature.get('done_criteria') == blocks[feature['name']] for feature in features
    )
