# 거절된 후보는 진단 자료로만 사용하며 수정 권한을 부여하지 않는다.
from __future__ import annotations
from dataclasses import dataclass
from core.planning_schema import FEATURE_LINK_PATHS, IDENTITIES, SYSTEM_OWNED_PATHS
from extraction.structured_contracts import issue_id, issue_locations

_REPLAN_GUIDANCE = (
    'repair_replan은 거절된 교정의 분류 이견을 설명하는 읽기 전용 진단이다. '
    'candidate_json/current_draft는 마지막 채택 초안이며 거절된 값은 적용되지 않았다. '
    '기존 오류의 사실과 실제 누락 여부를 전체 원문·현재 초안에서 독립 재검토한다. '
    '이전 교정 대상은 틀릴 수 있고 진단의 대안 위치 역시 권한이나 정답이 아니다. '
    '누락 사실 자체가 여전히 동일하다면 kind, description, source_indices를 이전 오류와 정확히 동일하게 유지하고 '
    '오직 독립 확인된 정확한 targets를 새로 지정한다. 서로 다른 이전 사실은 각각 보존한다. '
    '이전 대상의 잘못된 신규 값은 현재 초안에 없으므로 제거하라는 교정을 만들지 않는다. '
    '모든 원문 사실, 필드 영수증 및 독립 판단 요건은 그대로 적용한다. '
    '새로운 대상이나 기존 오류가 불확실하면 억지로 승인하지 않고 보류한다.'
)


# 검증된 오류에 해당하는 수정 권한을 모은다.
def _rights(issue):
    return frozenset((t.path, t.local_key, t.action) for t in issue_locations(issue))


# 재계획에 사용할 수 있는 일반 오류인지 확인한다.
def _ordinary(issue):
    return not (issue._completion_gap or issue._completion_fact or issue._grounded_identity_targets
                or issue._pending_completion_overlap)


# 오류의 유효한 원문 번호를 모은다.
def _refs(issue, count):
    refs = frozenset(issue.source_indices)
    return refs if refs and all(0 <= n < count for n in refs) else frozenset()


# 정확한 원문 사실을 구분할 비교 키를 만든다.
def _fact_key(issue):
    # 정확히 같은 사실만 비교하고 비슷한 표현이나 같은 원문 번호를 의미 일치로 간주하지 않는다.
    return issue.kind, (issue._original_description or issue.description).strip(), tuple(sorted(set(issue.source_indices)))


# 분류 오류 재계획에 허용된 원문과 수정 범위를 담는다.
@dataclass(frozen=True)
class ReplanScope:
    affected_ids: frozenset[str]
    stale: frozenset[tuple]
    alternatives: frozenset[tuple]
    source_indices: tuple[int, ...]
    diagnostic: str

    # 제한된 재계획에 사용할 검토 문맥을 만든다.
    def request_context(self):
        # 수정 권한 목록을 정해진 순서의 레코드로 바꾼다.
        def records(values):
            return [dict(path=p, local_key=k, action=a) for p,k,a in sorted(values,key=repr)]
        return {'affected_issue_ids': sorted(self.affected_ids), 'rejected_targets': records(self.stale),
                'read_only_alternatives': records(self.alternatives), 'source_indices': list(self.source_indices),
                'rejected_classification': self.diagnostic}


# 잘못 분류된 사실을 다시 배치할 수 있는 범위를 계산한다.
def classification_replan_scope(verdict, plan, bad, changes, draft, template, segment_count):
    if len(bad) != 1:
        return None
    finding, affected = bad[0]
    refs = _refs(finding, segment_count)
    if finding.kind != 'classification' or not _ordinary(finding) or not refs or not affected:
        return None
    rights = _rights(finding)
    if len(rights) < 2 or any(a != 'upsert' for _,_,a in rights):
        return None
    changed = {(c['path'], c['local_key']) for c in changes}
    existing = {(f.path, f.local_key) for f in draft.fields
                if not f.feature_keys and f.value not in (None, '', [])}
    for path, key, _ in rights:
        parent, _, leaf = path.rpartition('.')
        if ((path,key) not in existing or template.fields.get(path) not in ('text','list')
                or path in FEATURE_LINK_PATHS or path in SYSTEM_OWNED_PATHS
                or path == 'release_scope.features.done_criteria' or leaf == IDENTITIES.get(parent)
                or (parent in template.rows and not key) or (parent not in template.rows and key is not None)):
            return None
    stale = frozenset(t for t in rights if t[:2] in changed and t[:2] in affected and t in plan.allowed)
    alternatives = rights - stale
    # 이동이 필요한 필드 하나와 변경되지 않은 서로 다른 기존 필드들을 대상으로 한다.
    if len(stale) != 1 or not alternatives or any(t[:2] in changed or t in plan.allowed for t in alternatives):
        return None
    ids = set()
    for issue in verdict.issues:
        r = _rights(issue)
        if not r.intersection(stale):
            continue
        prior_refs = _refs(issue, segment_count)
        if (issue.kind != 'missing' or issue._held_targets or not _ordinary(issue)
                or r != stale or not prior_refs or not prior_refs <= refs):
            return None
        ids.add(issue_id(issue))
    if not ids:
        return None
    # 다른 오류나 보류된 오류, 기존 오류를 새로운 수정 권한으로 바꾸지 않는다.
    if any(_rights(i).intersection(alternatives) for i in verdict.issues):
        return None
    return ReplanScope(frozenset(ids), stale, alternatives, tuple(sorted(refs)), finding.description)


# 새 재계획이 기존 검증 근거와 허용 범위를 지키는지 확인한다.
def verified_replan(previous, old_plan, fresh, new_plan, scope):
    if fresh.valid or not fresh.issues or not new_plan.allowed:
        return False
    if new_plan.allowed & scope.stale or new_plan.original_allowed & scope.stale:
        return False
    if any(_rights(i).intersection(scope.stale) for i in fresh.issues):
        return False
    unchanged = old_plan.allowed - scope.stale
    if not unchanged <= new_plan.allowed or not new_plan.allowed <= unchanged | scope.alternatives:
        return False
    if not new_plan.original_allowed <= (old_plan.original_allowed - scope.stale) | scope.alternatives:
        return False
    newly_allowed = new_plan.allowed - unchanged
    if not newly_allowed:
        return False
    # 새 대체 수정 권한은 검증된 일반 누락 오류에서만 가져오고 다른 오류나 보류·근거 부족 오류에서 가져오지 않는다.
    linked = set()
    matched_ids = set()
    for old in previous.issues:
        if issue_id(old) not in scope.affected_ids:
            matches = [i for i in fresh.issues if i == old]
            if len(matches) != 1:
                return False
            matched_ids.add(issue_id(matches[0]))
            continue
        matches = [i for i in fresh.issues if _fact_key(i) == _fact_key(old)]
        if len(matches) != 1:
            return False
        i = matches[0]
        rights = _rights(i)
        if (i.kind != 'missing' or i._held_targets or not _ordinary(i) or not rights
                or len(rights) != 1 or not rights <= newly_allowed or not i.targets):
            return False
        linked.update(rights)
        matched_ids.add(issue_id(i))
    if linked != newly_allowed:
        return False
    # 경로가 늘지 않아도 새로운 수정 가능 오류는 제한된 재계획에서 제외한다.
    # 새 미해결 오류는 누락하지 않고 읽기 전용으로 남긴다.
    return all(issue_id(i) in matched_ids or
               (not i.targets and not _rights(i).intersection(scope.alternatives | unchanged))
               for i in fresh.issues)
