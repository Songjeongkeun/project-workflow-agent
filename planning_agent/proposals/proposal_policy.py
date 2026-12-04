# 자동 필수 제안과 요청 기반 선택 제안의 범위를 구분하고 기존 확정값과 충돌을 검사한다.

from __future__ import annotations

import re
from dataclasses import dataclass
from core.technology_policy import (CORE_ROLES, ROLE_LABELS, missing_technology_areas,
                                    technology_roles, covered_technology_areas,
                                    requested_technology_areas)

POLICY_VERSION = 'required-or-requested-v1'
DONE_PATH = 'release_scope.features.done_criteria'
BEHAVIOR_PATH = 'release_scope.features.behavior_and_value'


_CRITERION_PLACEHOLDER = re.compile(
    r'^(?:미정|없음|추후\s*(?:결정|작성|정의|확정)|tbd|todo|n/?a|정상\s*(?:동작|작동|처리|실행)(?:\s*(?:한다|함|할\s*것|확인|여부|해야\s*한다|해야\s*함))?|'
    r'성공|완료|동작함|작동함|기능\s*(?:완료|구현)(?:\s*(?:확인|여부))?|테스트\s*통과|완료\s*조건\s*확인|works?|works\s*correctly|test\s*passes)[.!。\s]*$', re.I)



_SAFE_DETAIL_PLACEHOLDER = re.compile(
    r'^(?:세부\s*)?(?:기능\s*의\s*)?(?:구현\s*(?:방법|방식|세부\s*사항|상세)|'
    r'세부\s*구현|구현\s*상세|implementation\s*(?:details?|method))\s*(?:은|는|이|가|:)??\s*'
    r'(?:아직\s*)?(?:미정(?:이다|임)?|추후\s*(?:결정|선정|구체화|정의)(?:한다|함|예정)?|tbd|undecided|not\s*decided)[.!。\s]*$', re.I)


# 완료 기준 목록에 빈 값이나 미정 표시가 아닌 항목이 있는지 검사한다.
def completion_sufficient(value):
    return isinstance(value,list) and any(isinstance(v,str) and v.strip() and not _CRITERION_PLACEHOLDER.fullmatch(v.strip()) for v in value)


# 기능 설명을 줄과 문장 경계에 따라 나눈다.
def _behavior_parts(value):
    if not isinstance(value,str):
        return []
    return [p.strip() for p in re.split(r'\n+|(?<=[.!。])\s+',value) if p.strip()]


# 기능 설명에 미정 표시 이외의 실제 내용이 있는지 확인한다.
def behavior_content_present(value):
    return any(not _SAFE_DETAIL_PLACEHOLDER.fullmatch(p) and not _CRITERION_PLACEHOLDER.fullmatch(p)
               for p in _behavior_parts(value))


# 실제 기능 설명과 함께 구현 상세의 명시적 미정 표현이 남아 있는지 확인한다.
def behavior_detail_gap(value):
    parts=_behavior_parts(value)
    return bool(any(_SAFE_DETAIL_PLACEHOLDER.fullmatch(p) for p in parts)
                and behavior_content_present(value))


# 기존 확정 문장을 유지하면서 명시된 상세 미정 부분만 보완했는지 검사한다.
def behavior_supplement_valid(previous, proposed):
    if not behavior_detail_gap(previous) or not isinstance(proposed,str) or not proposed.strip():
        return False
    retained=[p for p in _behavior_parts(previous) if not _SAFE_DETAIL_PLACEHOLDER.fullmatch(p)]
    if any(p not in proposed for p in retained) or any(_SAFE_DETAIL_PLACEHOLDER.fullmatch(p) for p in _behavior_parts(proposed)):
        return False
    residue=proposed
    for p in retained:
        residue=residue.replace(p,'',1)
    return bool(residue.strip(' \n\t.,;。!'))


# 상세 보완 제안이 필요한 실제 기능 ID를 수집한다.
def detail_feature_ids(document):
    return sorted(f['id'] for f in (document.get('release_scope') or {}).get('features',[])
                  if f.get('id') and f.get('included_in_release') is True and behavior_detail_gap(f.get('behavior_and_value')))





_REQUEST_END=re.compile(r'(?:추천|제안)\s*(?:해\s*(?:줘|주세요|줄래|주라|주실래요)|부탁(?:해|해요|드립니다)?|줘|주세요|해)\s*[.!?。！？]*$',re.I)
_EDIT_INTENT=re.compile(r'수정|변경|삭제|승인|반려|확정|반영|적용|바꿔|추가\s*해|구현\s*해|만들어\s*줘')


# 전체 입력이 명시적인 추천·보완 요청인지 확인한다.
def explicit_recommendation(text):
    if not isinstance(text,str):
        return None
    raw=text.strip()
    if not raw or len(raw)>160 or '\n' in raw or raw.startswith('/') or _EDIT_INTENT.search(raw):
        return None
    if not _REQUEST_END.search(raw):
        return None
    if re.search(r'(?:사용자|회원|직원|고객)에게\s*.+(?:추천|제안)\s*해',raw) or re.search(r'추천\s*기능을?\s*(?:추가|구현|제공)',raw):
        return None
    
    # 제안해 달라는 표현이 있어도 명시된 추천 범주에 맞춰 요청 범위를 판단한다.
    if '추천' not in raw and not re.search(r'선택|개선|기술|스택|프레임워크|라이브러리|예외|완료\s*조건|수용\s*기준|기능|흐름|화면|데이터|정책|프로젝트\s*유형|디자인|\bdb\b',raw,re.I):
        return None
    return raw


# `RecommendationScope`의 request · kinds · technology_areas · feature_ids · patch_prefixes 필드와 검증 계약을 정의한다.
@dataclass(frozen=True)
class RecommendationScope:
    request: str | None = None
    kinds: frozenset[str] = frozenset()
    technology_areas: frozenset[str] = frozenset()
    feature_ids: frozenset[str] = frozenset()
    patch_prefixes: tuple[str,...] = ()
    broad_technology: bool = False


# 추천 요청의 기술·기능·정책 범위를 기존 요구사항과 연결한다.
def recommendation_scope(request, document):
    text=explicit_recommendation(request)
    if not text:
        return RecommendationScope()
    areas=frozenset(requested_technology_areas(text))
    kinds=set();prefixes=[]
    tech=bool(areas or re.search(r'기술\s*(?:스택)?|tech\s*stack|라이브러리|프레임워크|런타임|\bdb\b|개발\s*언어',text,re.I))
    if tech:
        kinds.add('T')
    if re.search(r'예외|오류\s*처리|실패\s*처리|exception',text,re.I):
        kinds.update(('E','L'))
    if re.search(r'완료\s*(?:조건|기준)|수용\s*기준|acceptance\s*criteria',text,re.I):
        kinds.update(('C','S'));prefixes.append(DONE_PATH)
    if re.search(r'프로젝트\s*유형|서비스\s*유형',text):
        kinds.add('P')
    if re.search(r'(?:사용자\s*)?흐름|플로우|user\s*flow',text,re.I):
        kinds.update(('F','S'));prefixes.append('user_experience.flow')
    if not tech and re.search(r'화면|\bui\b|\bux\b',text,re.I):
        kinds.add('S');prefixes.append('user_experience.screens.')
    if not tech and re.search(r'데이터|입력\s*검증|보관',text):
        kinds.add('S');prefixes.append('data_rules.')
    if not tech and re.search(r'정책|규칙',text):
        kinds.add('S');prefixes.append('policies.')
    if not tech and re.search(r'기능|동작|세부\s*내용|구현\s*방법',text):
        kinds.add('S');prefixes.append(BEHAVIOR_PATH)
    features=[f for f in (document.get('release_scope') or {}).get('features',[]) if f.get('included_in_release') is True and f.get('id')]
    requested_ids=set(re.findall(r'FEAT-[0-9]+',text,re.I))
    if requested_ids and not {i.upper() for i in requested_ids}<={f['id'] for f in features}:
        return RecommendationScope(request=text)
    named=frozenset(f['id'] for f in features if (f['id'] in text.upper() or
                    isinstance(f.get('name'),str) and f['name'].strip() and f['name'].strip() in text))
    if named and not kinds:
        kinds.add('S');prefixes.append(BEHAVIOR_PATH)
    
    
    broad=bool(re.fullmatch(r'(?:(?:이|현재|우리|지금)\s*)?(?:(?:기획서|프로젝트|요구사항|서비스)(?:에\s*대한|의|을|를)?\s*)?(?:AI\s*)?(?:추천|제안)\s*(?:해\s*(?:줘|주세요|줄래|주라|주실래요)|부탁(?:해|해요|드립니다)?|줘|주세요|해)[.!?。！？\s]*',text,re.I)
               or re.fullmatch(r'(?:(?:이|현재|우리|지금)\s*)?(?:(?:기획서|프로젝트|요구사항|서비스)(?:에|에서|의)?\s*)?(?:선택적(?:인)?\s*)?(?:추가\s*)?(?:개선\s*(?:사항|점|안)|보완\s*(?:사항|점|안))(?:을|를|도)?\s*(?:추천|제안)\s*(?:해\s*(?:줘|주세요|줄래|주라|주실래요)|부탁(?:해|해요|드립니다)?|줘|주세요|해)[.!?。！？\s]*',text,re.I))
    if broad and not kinds:
        kinds.update(('T','E','L','S','P','F'));prefixes.extend(('release_scope.features.','user_experience.','data_rules.','policies.'))
    return RecommendationScope(request=text,kinds=frozenset(kinds),technology_areas=areas,
                               feature_ids=named,patch_prefixes=tuple(dict.fromkeys(prefixes)),
                               broad_technology='T' in kinds and not areas)


# 자동 필수 제안과 요청 기반 선택 제안의 허용 범위를 구성한다.
def policy_manifest(document,state,request=None):
    scope=recommendation_scope(request,document)
    required_done=[f['id'] for f in (document.get('release_scope') or {}).get('features',[])
                   if f.get('included_in_release') is True and f.get('id') and not completion_sufficient(f.get('done_criteria'))]
    detail_ids=detail_feature_ids(document)
    missing_tech=missing_technology_areas(document,state)
    return {'version':POLICY_VERSION,'missing_technology_areas':missing_tech,
            'missing_technology_labels':{k:ROLE_LABELS[k] for k in missing_tech},
            'missing_completion_feature_ids':required_done,
            'missing_detail_feature_ids':detail_ids,
            'required_detail_targets':[{'path':BEHAVIOR_PATH,'item':rid,'feature_id':fid}
                                       for rid,fid in state.public_ids.items() if fid in detail_ids] if state else [],
            'recommendation_request':scope.request,'optional_kinds':sorted(scope.kinds),
            'optional_technology_areas':sorted(scope.technology_areas),
            'optional_technology_any':scope.broad_technology,
            'optional_feature_ids':sorted(scope.feature_ids),
            'optional_patch_prefixes':list(scope.patch_prefixes)}


# 요청 범위에 포함된 실제 기능만 선택한다.
def _scoped_features(ids,scope):
    return not scope.feature_ids or bool(ids) and set(ids)<=scope.feature_ids


# 제안 수정이 요청한 기능·필드 범위 안에 있는지 확인한다.
def _scoped_patch(patch,scope):
    if 'S' not in scope.kinds or not _scoped_features(patch.related_features,scope):
        return False
    return all(any(target.path==prefix or prefix.endswith('.') and target.path.startswith(prefix)
                   for prefix in scope.patch_prefixes)
               for target in [patch.target,*[d.target for d in patch.dependents]])


# 현재 부족한 필수 항목을 해결하는 수정인지 확인한다.
def _required_patch(patch,document,state):
    if state is None or patch.target.path!=BEHAVIOR_PATH or patch.dependents:
        return False
    fid=state.public_ids.get(patch.target.item)
    feature=next((f for f in (document.get('release_scope') or {}).get('features',[])
                  if f.get('id')==fid and f.get('included_in_release') is True),None)
    return bool(feature and fid in detail_feature_ids(document) and patch.related_features==[fid]
                and behavior_supplement_valid(feature.get('behavior_and_value'),patch.value))


# 선택 제안의 범위 밖 후보를 의미 검토 전에 분리한다.
def restrict_draft(draft, document, state, request=None, *, trace=None):
    result=draft.model_copy(deep=True)
    scope=recommendation_scope(request,document)
    missing=set(missing_technology_areas(document,state)); original_missing=set(missing)
    retained=[]
    for entry in result.technology:
        roles=covered_technology_areas([entry])
        optional= 'T' in scope.kinds and bool(scope.broad_technology or technology_roles(entry)&scope.technology_areas)
        if roles&missing or optional:
            retained.append(entry)
            missing-=roles
    result.technology=retained
    result.project_type=result.project_type if 'P' in scope.kinds else None
    result.flow=result.flow if 'F' in scope.kinds else None
    result.exceptions=[e for e in result.exceptions if 'E' in scope.kinds and _scoped_features(e.related_features,scope)]
    result.exception_links=[e for e in result.exception_links if 'L' in scope.kinds and _scoped_features([e.feature_id],scope)]
    
    
    result.delivery_details=[d for d in result.delivery_details if 'S' in scope.kinds and BEHAVIOR_PATH in scope.patch_prefixes and _scoped_features([d.feature_id],scope)]
    result.patches=[p for p in result.patches if _required_patch(p,document,state) or _scoped_patch(p,scope)]
    
    
    if trace and result!=draft:
        trace('proposal_policy_quarantine',{'policy':POLICY_VERSION,'missing_technology_areas':sorted(original_missing),
            'removed_counts':{name:len(getattr(draft,name))-len(getattr(result,name)) for name in ('technology','exceptions','exception_links','patches','delivery_details')},
            'removed_project_type':bool(draft.project_type and not result.project_type),
            'removed_flow':bool(draft.flow and not result.flow)})
    return result


# 생성·재검토·수정·승인 경계에서 제안 정책 위반을 검사한다.
def policy_issues(draft,document,state,request=None,*,require_coverage=True):
    issues=[]
    restricted=restrict_draft(draft,document,state,request)
    if restricted!=draft:
        issues.append('proposal_outside_authorized_scope')
    if require_coverage:
        required=set(missing_technology_areas(document,state))
        uncovered=required-covered_technology_areas(draft.technology)
        if uncovered:
            issues.append('technology_missing_required_proposal')
            issues.extend('technology_area_missing:'+role for role in sorted(uncovered))
        covered_details={state.public_ids.get(p.target.item) for p in draft.patches if _required_patch(p,document,state)} if state else set()
        issues.extend('required_feature_detail_missing:'+fid for fid in detail_feature_ids(document) if fid not in covered_details)
    return issues
