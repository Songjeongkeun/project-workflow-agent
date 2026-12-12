# 읽기 전용 평가 응답의 형식과 근거 범위를 확인한다.
from core.planning_schema import FEATURE_LINK_PATHS, SYSTEM_OWNED_PATHS

COMPLETION_PATH = 'release_scope.features.done_criteria'


# 검토 대상에 맞는 완료 기준 또는 복수 필드 근거 형식을 선택한다.
def current_evidence_mode(kind, targets):
    if kind != 'classification' or not isinstance(targets, (list, tuple)) or not targets:
        return None
    # 딕셔너리나 객체에서 지정한 검토 속성을 읽는다.
    def get(target, key):
        return target.get(key) if isinstance(target, dict) else getattr(target, key, None)
    paths = [get(t, 'path') for t in targets]
    if any(not isinstance(p, str) or not p for p in paths) or any(
            get(t, 'action') != 'upsert' for t in targets):
        return None
    if all(p == COMPLETION_PATH for p in paths):
        return 'completion'
    # 완료 기준과 관계 검토 계약은 일반 복수 필드 검토와 분리하며, 중복 주소는 허용하지 않는다.
    keys = [get(t, 'local_key') for t in targets]
    if any(k is not None and not isinstance(k, str) for k in keys):
        return None
    if (len(paths) >= 2 and len(set(zip(paths, keys))) == len(paths)
            and all(p != COMPLETION_PATH and p not in FEATURE_LINK_PATHS
                    and p not in SYSTEM_OWNED_PATHS for p in paths)):
        return 'multi_field'
    return None
