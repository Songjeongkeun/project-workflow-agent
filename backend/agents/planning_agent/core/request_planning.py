# 자연어 요청을 순서와 의존성이 있는 작업으로 해석하고 독립 검토를 거쳐 실행 계획을 만든다.

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from core.model_runtime import run_model_stage
from core.technology_policy import ROLE_LABELS

QueryKind=Literal['unknown','all','summary','feature','features','criteria','retention','data','screens','technology','permissions','exceptions','validation','integrity','behavior','excluded','platforms','goals','policies','deferred','undecided','target']
ActionKind=Literal['requirements','read','questions','question-history','suggestions','state','sources','source','pending-inputs','retry-input','withdraw-input','resume','defer','propose','approve','reject','document-status','generate-document','approve-document','export','brief','handoff']

# 자연어 요청에서 구분한 하나의 실행 작업을 담는다.
class RequestAction(BaseModel):
    model_config=ConfigDict(extra='forbid')
    action: ActionKind = Field(description='requirements는 신규/추가/수정/삭제/답변 원문을 후속 변경 처리로 전달한다. 조회는 read, AI 후보 요청은 propose다.')
    source_text: str = Field(description='실제 사용자 원문 구절. requirements에서는 변경할 값·조건·보존 지시를 그대로 포함하며 이 단계에서 변경 작업을 작성하지 않는다.')
    query_kind: QueryKind=Field(default='unknown', description='read 전용 조회 종류. 다른 action의 unknown은 해당 없음이며 의도 불명확이라는 뜻이 아니다.')
    subject: str | None=Field(default=None, description='read 전용 조회 대상. requirements의 대상은 source_text에 보존한다.')
    target_id: str | None=None
    item_ids: list[str]=Field(default_factory=list)
    ordinal: int | None=Field(default=None,ge=1,strict=True)
    all_items: bool=False
    optional_recommendation: bool=False
    recommendation_kinds: list[Literal['C','T','E','L','S','P','F']]=Field(default_factory=list)
    technology_areas: list[str]=Field(default_factory=list)
    patch_areas: list[Literal['behavior','criteria','policies','data','screens','flow']]=Field(default_factory=list, description='명시적으로 요청한 선택적 propose의 보완 범위. requirements 수정 대상 지정에 사용하지 않는다.')
    feature_ids: list[str]=Field(default_factory=list, description='선택적 propose의 대상 기능. 일반 추가/수정/삭제는 빈 배열이며 대상은 source_text에서 후속 처리한다.')
    depends_on: list[StrictInt]=Field(default_factory=list)

# 사용자 요청의 작업 순서와 필요한 확인 질문을 담는다.
class RequestPlan(BaseModel):
    model_config=ConfigDict(extra='forbid')
    actions: list[RequestAction]=Field(default_factory=list)
    clarification: str | None=None

# 실행 계획의 검토 결과와 실제 확인한 작업 번호를 담는다.
class RequestReview(BaseModel):
    model_config=ConfigDict(extra='forbid')
    valid: bool
    issues: list[str]
    reviewed_action_indices: list[StrictInt]=Field(default_factory=list)
    clarification_reviewed: bool=False

ACTION_CONTRACT = """공유 작업 계약 — 계획 작성과 독립 검토에 동일하게 적용한다.
requirements: 신규 요구사항, 기존 값의 추가·수정·삭제, 질문 답변, 유지·미정 결정을 후속 요구사항 처리기에 전달하는 실행 작업이다. read(조회)가 아니다. 실제 변경 경로·작업·새 값은 후속 TurnPlan 및 그 독립 의미 검토가 결정한다. 이 단계의 source_text에 대상과 변경 방향·수치·조건·보존 지시가 그대로 있으면 전달할 변경 내용이 존재한다. 별도 patch 값이나 필드 경로가 없다는 이유로 미반영으로 판단하지 않는다.
requirements의 query_kind=unknown은 조회 종류 '해당 없음'이다. 변경 의도가 불명확하다는 뜻이 아니다. subject/target_id는 null, patch_areas/feature_ids/recommendation_kinds/technology_areas/item_ids는 빈 배열이다. 수정 대상을 이 필드에 강제하지 않는다. 필요 대상은 source_text와 현재 상태를 이용해 후속 변경 처리기가 식별한다.
read: 저장된 정보를 조회하는 작업이며 query_kind와 subject가 조회 범위를 지정한다. 원문의 변경 지시를 read로 대체하면 안 된다.
read_targets 목록이 제공되면 자유 표현의 섹션·항목·필드 조회는 query_kind=target, subject=목록의 ref를 사용한다. 실제 입력이 특정 필드면 해당 필드의 ref만 사용한다. 가능한 대상이 여러 개이거나 해당 대상이 없으면 clarification을 반환한다. 조회 대상을 추측하거나 전체/요약으로 확대하지 않는다.
전체 컬렉션은 컬렉션 ref 한 개로 읽는다. 기능 전체의 완료 기준은 query_kind=criteria, subject=null인 읽기 한 개로 표현한다. 전체 행을 개별 read action으로 열거하지 않는다. 모든 읽기에서 item_ids/ordinal/all_items는 제안 선택 전용이므로 사용하지 않는다.
미확정·아직 결정되지 않은 필수 사항 조회는 query_kind=undecided로 표현한다. 무결성 정책(integrity), 전체 요구사항 또는 질문 없음으로 대신 답하지 않는다. 조회만으로 새 필수 질문을 확정하거나 상태를 변경하지 않는다.
propose: AI의 미확정 후보를 요청한다. optional_recommendation과 recommendation_kinds/technology_areas/patch_areas/feature_ids는 이 작업의 추천 범위 전용이다. 사용자가 직접 결정한 변경을 추천으로 바꾸지 않는다.
변경 후 조회를 요청하면 requirements 다음에 read를 배치하고 필요한 의존성을 둔다. 변경 원문을 빠뜨리거나 의미를 왜곡한 계획, 범위를 임의 확대한 계획, 없는 대상을 추측하는 계획은 여전히 거부한다. 원문에 없는 유지 조건을 source_text에 새로 써 넣지 않는다.
"""

PLAN_PROMPT="""너는 기획 Agent의 자연어 작업 해석기다. 원문 의미와 현재 상태로 RequestPlan을 작성한다.
Python 명령 문구나 정규식에 사용자가 맞춰 말할 필요는 없다. 동의어·조사·띄어쓰기·복합 문장을 의미로 해석한다.
이 단계는 해석일 뿐 실행·요구사항 확정이 아니다. source_text는 사용자 원문에 있는 실제 연속 구절이다.
조회는 read와 query_kind, 실제 기능 ID/정확한 이름인 subject로 표현한다. 프로젝트 전체 조회는 subject=null.
보관 정책, 출시 제외 항목, 기술 스택 등을 함께 물으면 각각 read 작업으로 나눈다. 없는 대상은 없는 이름 그대로 남기고 다른 대상으로 대체하지 않는다.
'신청 취소 완료 기준과 전체 예외'는 기능 criteria와 subject=null exceptions이다. 서비스 자체가 정보를 표시해야 한다는 동작 설명은 조회 명령이 아니다.
신규 기획, 기능 설명, 추가·수정·삭제·질문 답변·미정 결정은 requirements로 보낸다. 일반적인 서비스 설명을 Agent 승인/반려로 해석하지 않는다.
긴 첫 요구사항은 하나의 requirements에 원문 전체를 유지한다. 첫 추출과 후속 수정·질문 답변은 후속 검증기가 처리한다.
복합 요청의 모든 의도를 빠짐없이 표현하고, 의도와 관계없는 작업을 추가하지 않는다. 요구사항 변경 구절은 조건·예외·보존 지시까지 source_text에 함께 보존한다.
기획서 생성에 조건을 붙였으면 조건을 requirements로 먼저 검토하고 그 뒤 generate-document를 배치한다. 뒤 작업이 앞 결과를 요구하면 depends_on에 앞 actions의 0 기반 번호를 넣는다.
독립 조회는 다른 조회 실패와 무관하게 실행한다. 문서 생성은 승인과 다르며 approve-document는 사용자가 명시적으로 현재 문서를 승인할 때만 사용한다.
approve/reject는 기획 Agent의 기존 제안에 대한 명시적 결정이다. pending_proposals를 보고 실제 P ID와 item_ids를 사용한다. '두 번째만'은 ordinal=2로 표현할 수 있다. 전체 결정만 all_items=true다.
지정한 제안이 없거나 모호하면 임의 대상을 고르지 않는다. 이미 표시되지 않은 새 제안을 같은 요청에서 승인하지 않는다.
propose는 부족한 부분 보완 요청이고, 선택적 추천을 명시했을 때만 optional_recommendation=true다. 요청된 추천 종류·기술 영역·기능만 한정한다. S(필드 보완)를 요청하면 patch_areas에 behavior/criteria/policies/data/screens/flow 중 실제 요청 영역만 넣는다. 임의로 전체 보완 범위를 허용하지 않는다. 종류가 특정되지 않은 선택적 개선은 recommendation_kinds=[]로 둔다.
CLI에 해당하는 질문·제안·문서 상태·미처리 요청·원문 조회도 action으로 표현할 수 있다. source/재처리/철회/질문 재개에는 실제 target_id를 넣는다.
질문 목록 questions는 현재 활성·보류 질문 조회이고 question-history는 전체 이력이다.
의도가 모호해서 실행 범위를 정할 수 없으면 actions=[]와 결정 하나를 묻는 clarification을 반환한다. 확인 질문을 명령이나 새 요구사항으로 저장하지 않는다.
"""
REVIEW_PROMPT="""원문과 현재 상태를 대조하여 Agent 작업 계획의 의미를 독립 검토한다. 실행하거나 새 계획을 작성하지 않는다.
원문의 모든 요청·조건·예외·보존 지시가 포함됐는지, 조회를 변경으로 또는 업무 동작을 Agent 명령으로 잘못 바꾸지 않았는지 확인한다.
source_text가 실제 구절인지, 조회 범위(기능별/전체), 대상, 작업 순서·의존성, 미정/유지, 추천 범위와 명시적 승인·반려 의도를 검토한다.
제안 선택은 실제 표시된 batch/items 또는 명시적 없는 ID와 일치해야 하며 새 제안을 미리 승인하면 안 된다. approve-document는 명시적 문서 승인이 있어야 한다.
긴 원문을 요약하며 일부 조건을 버리거나, 복합 요청의 한 작업만 수행하는 계획을 승인하지 않는다.
모든 action 인덱스를 reviewed_action_indices에 정확히 한 번 넣는다. clarification만 있는 경우 clarification_reviewed=true로 질문의 필요성과 범위를 검토한다.
의미상 올바르면 valid=true,issues=[]다. 잘못됐으면 valid=false와 정확한 issues를 적는다. 정상 설명을 issues에 넣지 않는다.
"""

PLAN_PROMPT += '\n' + ACTION_CONTRACT
REVIEW_PROMPT += '\n' + ACTION_CONTRACT


# 요청 해석에 필요한 기존 기능·질문·제안·미처리 요청 목록을 구성한다.
def inventory(processor,state,text):
    from proposals.proposal_flow import pending_batch,active_items
    b=pending_batch(state)
    return {'source_text':text,'requirements':processor.template.export(state),
            'questions':[q.model_dump(mode='json') for q in state.questions],
            'deferred_questions':[q.model_dump(mode='json') for q in state.deferred_questions],
            'pending_inputs':[r.model_dump(mode='json') for r in state.input_requests if r.status=='pending'],
            'pending_proposals':None if b is None else {'id':b.id,'items':[{'id':i,'kind':k,'value':v.model_dump(mode='json') if hasattr(v,'model_dump') else v} for i,k,v in active_items(b)]},
            'technology_area_keys':list(ROLE_LABELS)}


# 요청의 종류와 대상 식별에 필요한 목록만 만들고 원본 요구사항은 변경하지 않는다.
def routing_requirements(document):
    scope = document.get('release_scope') or {}
    rules = document.get('data_rules') or {}
    return {
        'overview': {'project_name': (document.get('overview') or {}).get('project_name')},
        'release_scope': {
            'features': [{key: feature.get(key) for key in
                          ('id', 'name', 'included_in_release', 'behavior_and_value')}
                         for feature in scope.get('features', [])],
            'out_of_scope': scope.get('out_of_scope', []),
            'supported_platforms': scope.get('supported_platforms', []),
            'project_type': scope.get('project_type'),
            'tech_stack': [{key: row.get(key) for key in ('area', 'choice')}
                           for row in scope.get('tech_stack', [])],
        },
        'data_rules': {'fields': [{key: row.get(key) for key in ('name', 'purpose', 'related_features')}
                                 for row in rules.get('fields', [])]},
        'available_sections': {key: list(value) for key, value in document.items()
                               if isinstance(value, dict)},
    }


# 요청 계획의 작업 종류·대상·원문 범위·실행 의존성 형식을 검사한다.
def structural_issues(plan,text):
    import re
    issues=[]
    if bool(plan.actions)==bool(plan.clarification and plan.clarification.strip()):return ['request_plan_requires_actions_or_clarification']
    if len(plan.actions)>8:return ['too_many_request_actions']
    for i,a in enumerate(plan.actions):
        if not a.source_text.strip() or a.source_text not in text:issues.append('request_source_quote:'+str(i))
        if len(a.depends_on)!=len(set(a.depends_on)) or any(type(d) is not int or d<0 or d>=i for d in a.depends_on):issues.append('invalid_request_dependency:'+str(i))
        if a.action!='read' and (a.query_kind!='unknown' or a.subject is not None):issues.append('query_fields_on_nonread:'+str(i))
        if a.action not in ('approve','reject') and (a.item_ids or a.ordinal is not None or a.all_items):issues.append('selection_on_nondecision:'+str(i))
        if a.action in ('approve','reject'):
            if sum([bool(a.item_ids),a.ordinal is not None,a.all_items])!=1:issues.append('ambiguous_proposal_selection:'+str(i))
            if len(set(a.item_ids))!=len(a.item_ids) or any(not re.fullmatch(r'[CTEDLSPF][0-9]+',v) for v in a.item_ids):issues.append('invalid_proposal_item:'+str(i))
            if a.target_id is not None and not re.fullmatch(r'P[0-9]{4,}',a.target_id):issues.append('invalid_proposal_batch:'+str(i))
        elif a.action in ('source','retry-input','withdraw-input','resume'):
            patterns={'source':r'DOC-[0-9]{6,}','retry-input':r'I[0-9]{4,}','withdraw-input':r'I[0-9]{4,}','resume':r'Q[0-9]{4,}'}
            if not a.target_id or not re.fullmatch(patterns[a.action],a.target_id):issues.append('invalid_request_target:'+str(i))
        elif a.target_id is not None:issues.append('unexpected_request_target:'+str(i))
        if a.action!='propose' and (a.optional_recommendation or a.recommendation_kinds or a.technology_areas or a.patch_areas or a.feature_ids):issues.append('recommendation_on_other_action:'+str(i))
        if (a.recommendation_kinds or a.technology_areas or a.patch_areas or a.feature_ids) and not a.optional_recommendation:issues.append('recommendation_scope_requires_authorization:'+str(i))
        if set(a.technology_areas)-set(ROLE_LABELS):issues.append('unknown_technology_area:'+str(i))
        if 'S' in a.recommendation_kinds and not a.patch_areas:issues.append('patch_scope_required:'+str(i))
    return issues


# 명시적인 복수 조회보다 더 많은 행별 작업으로 계획을 쪼갠 경우 거부한다.
def read_collection_scope_issues(plan,text):
    import re
    if not re.search(r'(?:각|모든|전체)\s*(?:주요\s*)?기능(?:의)?\s*완료\s*(?:조건|기준)',text):
        return []
    from core.action_routing import plan_actions
    from core.read_queries import query_spec
    parts=plan_actions(text)
    if (len(parts)>1 and all(part['command']=='@read' and query_spec(part['text']) for part in parts)
            and sum(a.action=='read' for a in plan.actions)>len(parts)):
        return ['read_collection_fragmented']
    return []


# 미정 여부를 묻는 조회를 무관한 정책 조회로 바꾸는 계획을 거부한다.
def undecided_read_scope_issues(plan,text):
    import re
    if not re.search(r'미정|미확정|결정되지\s*않은|확정되지\s*않은|아직\s*결정하지\s*않은',text):
        return []
    from core.read_queries import query_spec
    if query_spec(text)=={'kind':'undecided'} and any(
            a.action=='read' and a.query_kind!='undecided' for a in plan.actions):
        return ['undecided_read_wrong_scope']
    return []


# 검토된 요청 계획을 실제 실행 가능한 명령과 요구사항 작업으로 변환한다.
def compile_actions(plan,state,processor):
    from proposals.proposal_flow import pending_batch,active_items
    actions=[];b=pending_batch(state)
    ids=[i for i,_,_ in active_items(b)] if b else []
    for a in plan.actions:
        cmd=None;extra={}
        if a.action=='read':
            cmd='@read';extra['query']={'kind':a.query_kind,**({'subject':a.subject} if a.subject else {})}
            if a.query_kind=='target':
                extra['query']={'kind':'target','ref':a.subject}
        elif a.action in ('approve','reject'):
            bid=a.target_id or (b.id if b else None)
            selected=a.item_ids or ([ids[a.ordinal-1]] if a.ordinal and a.ordinal<=len(ids) else []) or (ids if a.all_items else [])
            if not bid or not selected:cmd='@clarify';extra['clarification']='결정할 제안을 하나 지정해 주세요. 현재 제안 목록을 먼저 확인할 수 있어요.'
            else:cmd='/'+a.action+' '+bid+' '+','.join(selected)
        elif a.action!='requirements':cmd='/'+a.action+(' '+a.target_id if a.target_id else '')
        if a.action=='propose' and a.optional_recommendation:
            labels={'C':'완료 기준','T':'기술 스택','E':'예외 처리','L':'예외 처리','S':'','P':'프로젝트 유형','F':'사용 흐름'}
            kinds=[labels[k] for k in a.recommendation_kinds if labels[k]]
            patches={'behavior':'기능 동작','criteria':'완료 기준','policies':'정책','data':'데이터 항목','screens':'화면','flow':'사용 흐름'}
            kinds.extend(patches[k] for k in a.patch_areas)
            if a.technology_areas and 'T' not in a.recommendation_kinds:kinds.append('기술 스택')
            kinds.extend(ROLE_LABELS[k] for k in a.technology_areas)
            kinds.extend(a.feature_ids)
            extra['recommendation_request']=(' '.join(kinds)+'을 제안해 줘.') if kinds else '선택적인 개선 사항을 제안해 줘.'
        actions.append({'text':a.source_text,'command':cmd,'semantic':True,
                        'semantic_dependencies':a.depends_on,**extra})
    return actions


# LLM 요청 계획과 독립 검토를 실행한 뒤 검증된 순서별 작업을 반환한다.
def plan_request_actions(processor,state,text,*,trace=None,budget=None):
    payload=inventory(processor,state,text)
    from core.action_routing import command_for
    from core.read_queries import has_read_suffix, query_spec, standalone_lookup_body
    from core.read_targets import read_targets, target_catalog
    from providers.common.extractor import CommonExtractor
    from providers.gpt.runtime import DEFAULT_MODEL

    model = getattr(processor, 'model', None)
    use_target_model = (not isinstance(model, CommonExtractor) or
                        (model.provider_name == 'gpt' and model.runtime.settings.model == DEFAULT_MODEL))
    body = standalone_lookup_body(text) if not state.questions else None
    spec = query_spec(text) if body is not None else None
    standalone_read = (body is not None and command_for(text) in (None, '@read')
                       and (spec is None or spec['kind'] == 'unknown'))
    mixed_read = not state.questions and body is None and has_read_suffix(text)
    targets = read_targets(payload['requirements']) if state.cells and use_target_model and (standalone_read or mixed_read) else {}
    if targets:
        payload['read_targets'] = target_catalog(targets)

    # 요청 계획의 구조와 대상 범위 및 기능 참조를 확인한다.
    def check(plan):
        issues=structural_issues(plan,text)
        issues.extend(read_collection_scope_issues(plan,text))
        issues.extend(undecided_read_scope_issues(plan,text))
        known={f['id'] for f in payload['requirements']['release_scope']['features']}
        for a in plan.actions:
            if set(a.feature_ids)-known:issues.append('recommendation_feature_unknown')
            if a.query_kind == 'target' and a.subject not in targets:
                issues.append('read_target_not_in_catalog')
            if targets and standalone_read and (a.action != 'read' or a.query_kind in ('unknown', 'summary', 'all')):
                issues.append('standalone_read_requires_specific_read_or_clarification')
        if issues:return issues
        if trace:trace('request_plan_candidate',plan.model_dump(mode='json'))
        # 모든 계획 작업과 확인 질문이 빠짐없이 검토됐는지 확인한다.
        def receipt(review):
            expected=list(range(len(plan.actions)))
            if sorted(review.reviewed_action_indices)!=expected:return ['request_review_scope_mismatch']
            if bool(plan.clarification)!=review.clarification_reviewed:return ['request_clarification_receipt_mismatch']
            return []
        review=run_model_stage(processor.review_request,{**payload,'plan':plan.model_dump(mode='json')},RequestReview,
                               'review_request',check=receipt,trace=trace,budget=budget)
        if trace:trace('request_semantic_review',review.model_dump(mode='json'))
        return review.issues or ([] if review.valid else ['request_plan_semantically_rejected'])
    # 첫 해석은 목록을 사용하되, 검토 실패 후 재시도는 기존 전체 문맥으로 수행한다.
    def generate_plan(arguments):
        if arguments.get('recovery_feedback'):
            return processor.plan_request(arguments)
        return processor.plan_request({**arguments,
            'requirements': routing_requirements(arguments['requirements']),
            'routing_context_mode': 'catalog'})

    plan=run_model_stage(generate_plan,payload,RequestPlan,'plan_request',check=check,trace=trace,budget=budget)
    if plan.clarification:return [{'text':text,'command':'@clarify','semantic':True,'clarification':plan.clarification}]
    return compile_actions(plan,state,processor)
