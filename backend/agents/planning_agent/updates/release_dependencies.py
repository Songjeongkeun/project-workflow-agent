# 기능 삭제·출시 제외에 따른 전용 참조를 정리하고 오래된 출시 요약을 검사한다.

from core.planning_schema import Target, FEATURE_LINK_PATHS
from core.planning_logic import save_value, remove_item, source_evidence

FEATURE_INCLUDED = 'release_scope.features.included_in_release'
SCREEN_PARENT = 'user_experience.screens'


# 기능 삭제·출시 제외에 따른 전용 참조를 정리하고 공통 데이터는 보존한다.
def reconcile_feature_exclusions(before, result, plan, source, start, end, trace=None):
    state = result.state
    window = source.text[start:end]
    explicit = {}
    for op in plan.operations:
        if (op.path != FEATURE_INCLUDED or op.value is not False
                or op.action not in ('replace', 'record', 'answer') or not op.item
                or not any(token in window for token in ('제외', '빼', '삭제', '포함하지', '범위에서'))):
            continue
        rid = op.item
        if rid not in before.rows:
            continue
        old = before.cells.get(f'{FEATURE_INCLUDED}@{rid}')
        new = state.cells.get(f'{FEATURE_INCLUDED}@{rid}')
        if (old is None or old.value is not True or new is None or new.value is not False):
            continue
        feature_id = before.public_ids.get(rid)
        feature_name = before.rows[rid].label
        excluded = state.cells.get('release_scope.out_of_scope')
        if (not feature_id or not excluded or not isinstance(excluded.value, list)
                or feature_name not in excluded.value):
            continue
        explicit[feature_id] = (rid, feature_name)
    if not explicit:
        return []
    proofs = source_evidence(source,start,end,[window])
    actions = []
    for key, cell in list(state.cells.items()):
        path, sep, rid = key.partition('@')
        if path not in FEATURE_LINK_PATHS or not sep or not isinstance(cell.value,list):
            continue
        excluded_refs = [ref for ref in cell.value if ref in explicit]
        if not excluded_refs:
            continue
        retained = [ref for ref in cell.value if ref not in explicit]
        row = state.rows.get(rid)
        if not row:
            continue
        if row.path == SCREEN_PARENT and not retained:
            name_cell = state.cells.get(f'{SCREEN_PARENT}.screen_or_step@{rid}')
            if not name_cell or not isinstance(name_cell.value,str):
                continue
            remove_item(state,Target(path=f'{SCREEN_PARENT}.screen_or_step',item=rid),proofs)
            actions.append({'action':'retire_exclusive_screen','row_id':rid,'excluded_refs':excluded_refs})
            continue
        target = Target(path=path,item=rid)
        merged = list(cell.evidence)
        merged.extend(proof for proof in proofs if proof not in merged)
        save_value(state,target,cell,retained,merged,True)
        actions.append({'action':'unlink_excluded_feature','row_id':rid,'path':path,
                        'excluded_refs':excluded_refs,'retained_refs':retained})
    if trace and actions:
        trace('release_dependency_reconciled',{'features':list(explicit),'actions':actions})
    return actions


# 기능 삭제 후 구체적으로 겹치면서 그대로 남은 요약을 검토 대상으로 표시한다.
def stale_excluded_feature_summary(before, candidate):
    import re
    original = before.cells.get('overview.summary')
    current = candidate.cells.get('overview.summary')
    if not original or not current or original.value != current.value or not isinstance(current.value, str):
        return []
    failures = []
    summary = ' '.join(current.value.split())
    for rid, row in before.rows.items():
        if row.path != 'release_scope.features':
            continue
        key = f'{FEATURE_INCLUDED}@{rid}'
        old = before.cells.get(key)
        new = candidate.cells.get(key)
        if not old or not new or old.value is not True or new.value is not False:
            continue
        behavior = before.cells.get(f'release_scope.features.behavior_and_value@{rid}')
        if not behavior or not isinstance(behavior.value, str):
            continue
        words = re.findall(r'[^\s,.!?;:()]+', behavior.value)
        overlap = any(len(' '.join(words[i:i+2])) >= 6 and ' '.join(words[i:i+2]) in summary
                      for i in range(len(words)-1))
        if overlap:
            failures.append(f'excluded_feature_summary_stale:{before.public_ids.get(rid, rid)}')
    return failures


# 기존 출시 완료 기준의 전체 기능 수만 실제 포함 기능 수에 맞춘다.
# 기능이 늘어났다는 이유로 임의의 숫자, 부분 집합 또는 다른 필드를 변경하지 않는다.
def reconcile_release_feature_count(before, result, plan, source, start, end, trace=None):
    import re

    # 현재 출시 범위에 포함된 기능 행의 ID를 모은다.
    def included(state):
        return {rid for rid, row in state.rows.items() if row.path == 'release_scope.features'
                and (cell := state.cells.get(f'{FEATURE_INCLUDED}@{rid}')) is not None
                and cell.value is True}

    old_ids, new_ids = included(before), included(result.state)
    if not old_ids:
        return []
    def criteria_count(state, ids):
        return sum(len(cell.value) for rid in ids
                   if (cell := state.cells.get(f'release_scope.features.done_criteria@{rid}'))
                   and isinstance(cell.value, list))

    old_criteria, new_criteria = criteria_count(before, old_ids), criteria_count(result.state, new_ids)
    if len(old_ids) == len(new_ids) and old_criteria == new_criteria:
        return []
    feature_ops = [op for op in plan.operations
                   if op.path in ('release_scope.features.name', FEATURE_INCLUDED, 'release_scope.features.done_criteria')
                   and op.action in ('record', 'extend', 'replace', 'clear', 'answer', 'remove_item')]
    if not feature_ops:
        return []
    proofs = source_evidence(source, start, end,
                             list(dict.fromkeys(q for op in feature_ops for q in op.quotes)))
    if not proofs:
        return []
    # 문장 첫머리의 전체/총/주요/출시 대상 기능 수만 처리한다. 부분 검증 기준은 제외한다.
    pattern = re.compile(r'^(?P<prefix>\s*(?:(?:전체|총)\s*)?)(?P<count>\d+)'
                         r'(?P<suffix>\s*개(?:의)?\s*(?:주요|전체|출시\s*(?:대상|포함))\s*기능)'
                         r'(?=\s|의|을|를|이|가|은|는|과|와|에|[,.]|$)')
    pair_pattern = re.compile(r'^(?:전체\s*)?출시\s*(?:포함|대상)\s*기능\s*'
                              r'(?P<count>\d+)\s*개\s*(?:와|과|및)\s*'
                              r'완료\s*기준\s*(?P<criteria>\d+)\s*개(?=\s|[,.;]|$)')
    actions = []
    for key, old in before.cells.items():
        path, sep, rid = key.partition('@')
        if path != 'release_plan.milestones.completion_criteria' or not sep or not isinstance(old.value, str):
            continue
        current = result.state.cells.get(key)
        if not current or current.value != old.value:
            continue
        match = pattern.match(old.value) or pair_pattern.match(old.value)
        if not match or int(match['count']) != len(old_ids):
            continue
        if 'criteria' in match.groupdict() and int(match['criteria']) != old_criteria:
            continue
        following = old.value[match.end():]
        if re.search(r'(?:^|\s)(?:중(?:에서)?|가운데|일부|선택|우선|대표|최소|최대|이상|이하|내외|가량|정도|한정)(?:\s|$|의)', following) or re.match(r'\s*만', following):
            continue
        # '주요 기능' 등 실제 전체 수와 같은 기존 완료 기준을 보존하며 숫자만 갱신한다.
        revised = old.value[:match.start('count')] + str(len(new_ids)) + old.value[match.end('count'):]
        if 'criteria' in match.groupdict():
            updated = pair_pattern.match(revised)
            revised = (revised[:updated.start('criteria')] + str(new_criteria) +
                       revised[updated.end('criteria'):])
        evidence = list(current.evidence)
        evidence.extend(ref for ref in proofs if ref not in evidence)
        target = Target(path=path, item=rid)
        if save_value(result.state, target, current, revised, evidence, True):
            actions.append({'target':target.key(), 'before_count':len(old_ids), 'after_count':len(new_ids)})
    if trace and actions:
        trace('release_feature_count_reconciled', {'actions':actions})
    return actions
