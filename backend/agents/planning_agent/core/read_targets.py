# 현재 요구사항에서 읽기 전용 조회 대상을 찾고 저장된 값과 연결한다.

from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
import re

from core.planning_schema import IDENTITIES, LABELS, identity

# 섹션 별칭은 스키마에서 정하고, 저장 행의 이름과 ID는 현재 문서에서 읽는다.
SECTIONS = {
    'overview': ('프로젝트 개요',),
    'user_problem': ('대상 사용자 및 문제',),
    'goals': ('목표 및 성공 지표',),
    'release_scope': ('주요 기능 및 출시 범위',),
    'user_experience': ('사용자 흐름 및 화면 구성',),
    'policies': ('기능 정책 및 예외',),
    'data_rules': ('데이터 요소 및 처리 규칙',),
    'release_plan': ('출시 계획 및 검증', '출시 계획'),
}
COLLECTIONS = {
    'goals.metrics': '성공 지표',
    'release_scope.features': '기능 목록',
    'release_scope.tech_stack': '기술 스택',
    'user_experience.screens': '화면 구성',
    'policies.exceptions': '예외 처리',
    'data_rules.fields': '데이터 항목',
    'release_plan.milestones': '출시 일정',
    'release_plan.glossary_and_references': '용어 및 참고 자료',
}


# 기존 이름 정규화를 적용하고 대소문자를 구분하지 않도록 맞춘다.
def _normalize(text):
    return identity(text).casefold()


# 조회에 사용할 참조 경로, 표시 이름, 실제 저장 값을 함께 보관한다.
@dataclass(frozen=True)
class ReadTarget:
    ref: str
    path: str
    title: str
    aliases: tuple[str, ...]
    value: object
    is_feature: bool = False
    is_projection: bool = False


# 현재 문서에서 공개된 섹션, 항목, 필드의 조회 목록을 만든다.
def read_targets(document):
    from core.user_response import _FIELD_LABELS
    from core.data_requirement_read import required_display

    input_validation = (document.get('data_rules') or {}).get('input_validation')
    targets = {}
    for section, aliases in SECTIONS.items():
        fields = document.get(section)
        if not isinstance(fields, dict):
            continue
        ref = section
        targets[ref] = ReadTarget(ref, section, aliases[0], aliases, fields)
        for field, value in fields.items():
            path = f'{section}.{field}'
            if path not in LABELS and path not in COLLECTIONS:
                continue
            label = COLLECTIONS.get(path) or LABELS[path]
            label_aliases = (label, _FIELD_LABELS.get(field, label), path)
            targets[path] = ReadTarget(path, path, label, label_aliases, value)
            if path not in IDENTITIES or not isinstance(value, list):
                continue
            rows = [row for row in value if isinstance(row, dict) and isinstance(row.get(IDENTITIES[path]), str)
                    and row[IDENTITIES[path]].strip()]
            # 컬렉션의 같은 필드를 행마다 요청하지 않도록 하나의 집합 참조로 제공한다.
            scopes = ('기능', '주요 기능') if path == 'release_scope.features' else (label,)
            for leaf in sorted({key for row in rows for key in row if f'{path}.{key}' in LABELS}):
                leaf_label = _FIELD_LABELS.get(leaf, LABELS[f'{path}.{leaf}'])
                ref = f'{path}/*/{leaf}'
                field_labels = {leaf_label, LABELS[f'{path}.{leaf}']}
                if leaf == 'done_criteria':
                    field_labels.add('완료 기준')
                projection_aliases = tuple(f'{prefix} {scope}의 {field_label}'
                                           for prefix in ('각', '모든', '전체') for scope in scopes
                                           for field_label in sorted(field_labels))
                projection = [(row[IDENTITIES[path]],
                               required_display(row, input_validation) if path == 'data_rules.fields' and leaf == 'required'
                               else row.get(leaf)) for row in rows]
                targets[ref] = ReadTarget(ref, f'{path}.{leaf}', f'{label} · 각 항목 {leaf_label}',
                                          projection_aliases, projection, is_projection=True)
            names = Counter(_normalize(row[IDENTITIES[path]]) for row in rows)
            for row in rows:
                name = row[IDENTITIES[path]]
                row_id = row.get('id')
                keys = (name, row_id) if isinstance(row_id, str) and row_id else (name,)
                # 다른 항목의 변경에도 참조를 유지한다. ID가 없는 동명이름은 원래 행의 내용으로 구분한다.
                row_identity = row_id or (name if names[_normalize(name)] == 1 else row)
                key = sha256(json.dumps(row_identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
                row_ref = f'{path}/{key}'
                feature = path == 'release_scope.features'
                row_title = f'{label} · {name}' + (f' ({row_id})' if row_id else '')
                scopes = (label, *aliases)
                scoped_keys = (*keys, *(f'{scope}{suffix} {name}' for scope in scopes for suffix in ('', '의')))
                if feature:
                    scoped_keys += (f'{name} 기능', f'기능 {name}')
                targets[row_ref] = ReadTarget(row_ref, path, row_title, scoped_keys, row, feature)
                for leaf, content in row.items():
                    leaf_path = f'{path}.{leaf}'
                    if leaf_path not in LABELS:
                        continue
                    leaf_label = _FIELD_LABELS.get(leaf, LABELS[leaf_path])
                    field_aliases = {leaf_label, LABELS[leaf_path]}
                    if leaf == 'done_criteria':
                        field_aliases.add('완료 기준')
                    if leaf == 'schedule':
                        field_aliases.add('출시 일정')
                    qualified = tuple(f'{subject}{postposition} {alias}' for subject in scoped_keys
                                      for alias in sorted(field_aliases) for postposition in ('', '의'))
                    leaf_ref = f'{row_ref}/{leaf}'
                    display = (required_display(row, input_validation) if path == 'data_rules.fields' and leaf == 'required'
                               else content)
                    targets[leaf_ref] = ReadTarget(leaf_ref, leaf_path, f'{row_title} · {leaf_label}',
                                                   qualified, display)
    return targets


# 사용자가 입력한 이름을 대조하고 일치하는 대상을 모두 반환한다.
def matching_targets(targets, name):
    exact = _normalize(name)
    prefix = re.sub(r'^(?:현재|지금|최신|확정된)\s+', '', name)
    # 이름 끝에 조사가 포함될 수 있으므로 입력 표기 그대로 먼저 대조한다.
    for option in dict.fromkeys((exact, _normalize(prefix),
                                 _normalize(re.sub(r'(?:을|를|은|는|이|가|도|만)$', '', prefix)))):
        matches = [target for target in targets.values()
                   if any(_normalize(alias) == option for alias in target.aliases)]
        if matches:
            return matches
    return []


# 모델이 선택할 수 있도록 대상의 참조와 라벨만 전달한다.
def target_catalog(targets):
    return [{'ref': target.ref, 'path': target.path, 'title': target.title,
             'names': list(target.aliases[:2])} for target in targets.values()]
