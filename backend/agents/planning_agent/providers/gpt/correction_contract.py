# 이미 허용된 경로·행·작업 조합만 GPT 교정 응답에 담도록 제약하고 공통 근거 검사를 유지한다.
from functools import lru_cache
from typing import ClassVar, Literal, Union

from pydantic import Field, create_model, model_validator
from pydantic_core import PydanticCustomError

from core.object_contract import IndexedFact, ObjectDraft, ObjectPatch, Record, Section, Removal
from core.planning_schema import FEATURE_LINK_PATHS, SYSTEM_OWNED_PATHS


# 허용되는 교정 응답 자료형을 하나로 합친다.
def _union(types):
    return types[0] if len(types) == 1 else Union[tuple(types)]


# 중복된 수정 대상이 없는 교정 응답의 기본 계약을 정의한다.
class _UniqueSlotsPatch(ObjectPatch):
    section_groups: ClassVar[frozenset[str]] = frozenset()
    row_groups: ClassVar[frozenset[str]] = frozenset()

    # 기존 응답 계약이 허용하는 비어 있는 그룹을 정리한다.
    @model_validator(mode='before')
    @classmethod
    def omit_empty_groups(cls, data):
        # 기존 GPT 응답의 알려진 빈 그룹은 변경을 뜻하지 않으므로 허용한다. 알 수 없는 그룹과 권한 밖의 값은 제한한다.
        if not isinstance(data, dict) or not isinstance(data.get('upsert'), dict):
            return data
        upsert = data['upsert']
        cleaned = dict(upsert)
        for name in ('sections', 'rows'):
            items = upsert.get(name)
            if not isinstance(items, list):
                continue
            # 교정 작업 목록의 중복이나 잘못된 대상 형식을 검사한다.
            def empty_known(item):
                if not isinstance(item, dict) or item.get('facts') != []:
                    return False
                if name == 'sections':
                    return (set(item) == {'section', 'facts'} and isinstance(item['section'], str)
                            and item['section'] in cls.section_groups)
                return (set(item) == {'collection', 'key', 'facts'} and isinstance(item['collection'], str)
                        and item['collection'] in cls.row_groups and isinstance(item['key'], str)
                        and bool(item['key'].strip()))
            cleaned[name] = [item for item in items if not empty_known(item)]
        return dict(data, upsert=cleaned)

    # 실제 교정 작업에 같은 슬롯이 중복 지정됐는지 확인한다.
    @model_validator(mode='after')
    def unique_slots(self):
        seen = set()
        for group in [*self.upsert.sections, *self.upsert.rows]:
            parent, key = ((group.section, None) if isinstance(group, Section)
                           else (group.collection, group.key))
            for fact in group.facts:
                slot = (parent, key, fact.field)
                if slot in seen:
                    raise PydanticCustomError('duplicate_semantic_upsert_target', 'Repeated semantic upsert target')
                seen.add(slot)
        removed = set()
        for group in self.remove:
            for leaf in group.fields:
                slot = (group.group, group.key, leaf)
                if slot in removed:
                    raise PydanticCustomError('duplicate_semantic_remove_target', 'Repeated semantic removal target')
                removed.add(slot)
        # 승인된 널 초기화는 삭제 또는 값 반영으로 표현할 수 있다. 충돌은 기존 표준화 규칙으로 조정한다.
        return self


# 허용된 필드와 행을 기준으로 GPT 교정 응답 계약을 만든다.
@lru_cache(maxsize=16)
def _contract(fields, identities, targets):
    from pydantic import StrictStr, StrictBool
    kinds, identities = dict(fields), dict(identities)
    grouped = {}
    for path, key, action in targets:
        group, _, leaf = path.rpartition('.')
        grouped.setdefault((group, key, action), []).append(leaf)
    value_types = {'text': StrictStr, 'bool': StrictBool, 'list': list[StrictStr]}
    sections, rows, removals = [], [], []
    for i, ((group, key, action), leaves) in enumerate(sorted(grouped.items(), key=repr)):
        if action == 'remove':
            removals.append(create_model(f'ScopedRemoval_{i}', __base__=Removal,
                group=(Literal[group], ...), key=(Literal[key] if key is not None else type(None), ...),
                fields=(list[Literal[tuple(leaves)]], Field(min_length=1))))
            continue
        categories = {}
        for leaf in leaves:
            path = group + '.' + leaf
            kind = kinds[path]
            append = kind != 'bool' and leaf != identities.get(group) and path not in FEATURE_LINK_PATHS
            categories.setdefault((kind, append), []).append(leaf)
        fact_types = []
        for j, ((kind, append), members) in enumerate(categories.items()):
            fact_types.append(create_model(f'ScopedFact_{i}_{j}', __base__=IndexedFact,
                field=(Literal[tuple(members)], ...), value=(value_types[kind] | None, ...),
                mode=(Literal['set', 'append'] if append else Literal['set'], 'set')))
        base, disc, destination = (Record, 'collection', rows) if key is not None else (Section, 'section', sections)
        properties = {disc: (Literal[group], ...), 'facts': (list[_union(fact_types)], ...)}
        if key is not None:
            properties['key'] = (Literal[key], ...)
        destination.append(create_model(f'ScopedGroup_{i}', __base__=base, **properties))

    # 허용된 응답 후보가 있으면 목록 자료형을 만들고 없으면 빈 목록만 허용한다.
    def array(variants, fallback):
        if variants:
            return (list[_union(variants)], ...)
        return (list[fallback], Field(max_length=0))

    draft = create_model('ScopedSemanticDraft', __base__=ObjectDraft,
        sections=array(sections, Section), rows=array(rows, Record))
    # 전송·지침·진단이 기존 의미 교정 경로를 사용하도록 계약 이름을 유지한다.
    result = create_model('InitialTypedPatch', __base__=_UniqueSlotsPatch,
        upsert=(draft, ...), remove=array(removals, Removal))
    groups = {path.rpartition('.')[0] for path in kinds}
    result.section_groups = frozenset(groups - identities.keys())
    result.row_groups = frozenset(groups & identities.keys())
    return result


# 공통 교정 계획이 실제로 허용한 범위에서 전송용 응답 스키마를 만든다.
def scoped_patch_contract(payload):
    fields, identities = payload['fields'], payload['identities']
    kinds = {p: info['type'] if isinstance(info, dict) else info for p, info in fields.items()
             if p not in SYSTEM_OWNED_PATHS}
    raw = payload.get('repair_targets')
    if not isinstance(raw, list) or not raw:
        raise ValueError('missing_semantic_repair_targets')
    targets = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError('invalid_semantic_repair_target')
        path, key, action = item.get('path'), item.get('local_key'), item.get('action')
        if (not isinstance(path, str) or path not in kinds or action not in ('upsert', 'remove')
                or (path.rpartition('.')[0] in identities and (not isinstance(key, str) or not key.strip()))
                or (path.rpartition('.')[0] not in identities and key is not None)):
            raise ValueError('invalid_semantic_repair_target')
        targets.add((path, key, action))
    return _contract(tuple(sorted(kinds.items())), tuple(sorted(identities.items())), tuple(sorted(targets, key=repr)))
