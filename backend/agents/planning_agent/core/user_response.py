# 프로젝트의 실제 처리 결과·질문·제안·차단 사유·산출물을 사용자용 응답으로 구성한다.

from __future__ import annotations
from core.planning_logic import question_text, label, describe
from core.technology_policy import ROLE_LABELS
from proposals.proposal_flow import handoff_status, pending_batch, active_items
from questions.required_check import requirement_sufficient, question_key, KEYS, latest_required, advisory_question


# 저장된 기능 ID를 실제 기능 이름과 연결한다.
def feature_names(template, state):
    return {f['id']: f['name'] for f in template.export(state)['release_scope']['features']}


# 검토 대기 제안의 실제 ID·상태·항목을 구조화한다.
def proposal_rows(template, state):
    batch = pending_batch(state)
    if not batch:
        return []
    names = feature_names(template, state)
    rows=[]
    for number,(item,kind,value) in enumerate(active_items(batch),1):
        if kind=='C':
            title=f'{names.get(value.feature_id,"해당 기능")} 완료 기준'; details=list(value.criteria)
        elif kind=='T':
            title=f'{value.choice} ({ROLE_LABELS.get(value.area,value.area or "기술")})';details=[value.reason] if value.reason else []
        elif kind=='E':
            title='예외 처리';details=[value.condition+' → '+value.system_response]+[v for v in (value.user_guidance,value.recovery) if v]
        elif kind=='L':
            title=f'{names.get(value.feature_id,"해당 기능")} 예외 연결';details=[value.condition,value.reason]
        elif kind=='D':
            title=f'{names.get(value.feature_id,"해당 기능")} 전달 방식';details=[value.choice,value.reason]
        elif kind=='S':
            title=label(state,value.target);details=[f'{describe(value.previous_value)} → {describe(value.value)}',value.reason]
        else:
            title='프로젝트 유형' if kind=='P' else '사용 흐름';details=[value]
        rows.append({'number':number,'proposal_id':batch.id,'item_id':item,'title':title,'details':details,
                     'requires_reapproval':any(r.item_id==item for r in batch.completion_repairs)})
    return rows


# 미확정 제안과 승인·반려 방법을 사용자에게 표시한다.
def proposals_message(template,state):
    rows=proposal_rows(template,state)
    if not rows:
        return '검토 대기 중인 제안이 없어요. 필요하면 부족한 부분을 제안해 달라고 요청해 주세요.'
    lines=['아직 확정하지 않은 제안이에요. 내용을 확인해 주세요.']
    for r in rows:
        lines.append(f"{r['number']}. {r['title']} [{r['proposal_id']} {r['item_id']}]"+(' (교정되어 다시 확인 필요)' if r['requires_reapproval'] else ''))
        lines.extend('  - '+str(v) for v in r['details'] if v)
    lines.append('“모든 제안을 승인해 줘”, “첫 번째 제안만 승인해 줘” 또는 “두 번째 제안을 반려해 줘”라고 요청할 수 있어요.')
    return '\n'.join(lines)


# 현재 활성 질문의 ID·문장·상태를 구조화한다.
def question_rows(state):
    return [{'number':i,'question_id':q.id,'text':question_text(state,q)} for i,q in enumerate(state.questions,1)]


# 미처리 요청 유무에 맞춰 초안 확인·재처리·진단 확인 방법을 안내한다.
def verification_next_action(state):
    if state.initial_input_status == 'accepted' and state.initial_analysis_status != 'completed':
        return ('`/state`로 현재 초안을 확인하고 `/retry-initial`로 등록된 최초 요구사항의 분석을 다시 요청할 수 있어요. '
                '원문을 다시 등록할 필요는 없어요.')
    pending = [r for r in state.input_requests if r.status == 'pending']
    if pending:
        return ('“지금까지 정리한 요구사항 보여줘” 또는 `/state`로 검증 미완료 초안을 확인할 수 있어요. '
                '`/pending-inputs`로 요청 내용을 확인한 뒤, 해당 요청을 '
                f'`/retry-input {pending[0].id}`로 다시 처리할 수 있어요. '
                '여러 요청이 있으면 다시 처리할 요청의 ID를 사용해 주세요. '
                '같은 문제가 반복되면 현재 프로젝트 ID와 이번 실행의 진단 로그(.jsonl)를 전달해 주세요.')
    return ('“지금까지 정리한 요구사항 보여줘” 또는 `/state`로 검증 미완료 초안을 확인할 수 있어요. '
            '재처리 가능한 요청이 등록되지 않았어요. 현재 프로젝트 ID와 이번 실행의 진단 로그(.jsonl)를 '
            '전달해 원인을 확인해 주세요. 원문 전체를 반복 입력하거나 새 프로젝트를 만들 필요는 없어요.')


# 실제 수렴 판정에서 문서 생성과 인계를 막는 원인 및 다음 조치를 구성한다.
def blocker_details(template,state):
    doc=template.export(state);h=handoff_status(template,state);names=feature_names(template,state)
    result=[]
    # 인계 보류 이유와 다음 작업을 목록에 추가한다.
    def add(code,reason,next_action):
        result.append({'code':code,'reason':reason,'next_action':next_action})
    if state.initial_input_status == 'accepted' and state.initial_analysis_status != 'completed':
        add('initial_analysis_incomplete','최초 TXT 등록은 완료됐지만 최초 분석은 완료되지 않았어요.',
            '“최초 요구사항을 다시 분석해 줘”라고 요청해 주세요.')
        return result
    if not state.cells:
        if state.initial_input_status == 'not_received':
            add('empty','저장된 요구사항이 없어요.','지정된 planning_initial_input.txt 양식의 TXT 파일을 먼저 등록해 주세요.')
        else:
            add('empty','저장된 요구사항이 없어요.','필요한 요구사항을 자연어로 추가해 주세요.')
        return result
    if h['pending_inputs']:
        add('pending_input',f"처리하지 못한 요청이 {len(h['pending_inputs'])}개 있어요.",'“처리하지 못한 요청 보여줘”라고 요청한 뒤 다시 처리하거나 철회해 주세요.')
    if h['source_review_status']=='failed' or h['source_review_issues']:
        add('verification_failed','자동 검증을 완료하지 못했어요. 현재 초안은 검증 미완료 상태여서 기획서 생성을 보류했어요.',verification_next_action(state))
        return result
    elif h['status']=='semantic_review_required':
        add('semantic_review_required','현재 요구사항 버전의 원문 검증이 완료되지 않았어요.','기존 내용을 확인하고 검증이 완료되지 않은 입력을 다시 처리해 주세요.')
    if h['assessment_pending']:
        add('assessment_pending','필수 질문이 남아 있는지 검토를 완료하지 못했어요.','요구사항의 부족한 부분을 다시 확인해 달라고 요청해 주세요.')
    if state.questions:
        add('questions',f'답변이 필요한 질문이 {len(state.questions)}개 있어요.','다음 질문에 답변해 주세요: '+question_text(state,state.questions[0]))
    
    missing=[]
    for token,title in [('purpose','프로젝트 목적'),('users','대상 사용자'),('features','핵심 기능'),('platform','서비스 제공 환경')]:
        if not requirement_sufficient(doc,token):missing.append(title)
    for feature in doc['release_scope']['features']:
        if feature['included_in_release'] is False:continue
        for token,title in [('behavior','동작'),('scope','출시 포함 여부')]:
            if not requirement_sufficient(doc,token+':'+feature['id']):missing.append(feature['name']+' '+title)
    if missing:
        add('missing_requirements','아직 확정되지 않은 필수 정보: '+', '.join(missing)+'.','해당 내용을 알려 주세요.')
    
    deferred=[]
    for q in state.deferred_questions:
        token=question_key(q) or f'decision:{q.id}'; event=latest_required(state,token)
        if q.kind=='conflict' or token.split(':',1)[0] in KEYS or (not advisory_question(q) and event is not None and event.status=='deferred' and event.question.id==q.id):
            deferred.append(question_text(state,q))
    if deferred or state.pending_answer_notes or any(t.split(':',1)[0] in KEYS for t in state.deferred_required):
        add('deferred_decision','아직 해결되지 않은 보류 결정이 있어요.'+(' '+deferred[0] if deferred else ''),'“보류한 질문 다시 보여줘”라고 요청하고 필요한 질문을 다시 열어 답변해 주세요.')
    tokens=h['missing_required_proposals']
    if tokens:
        needs=[]
        for t in tokens:
            if t=='technology':needs.extend(ROLE_LABELS.get(a,a) for a in h['missing_technology_areas'])
            elif t.startswith('done:'):needs.append(names.get(t.split(':',1)[1],'해당 기능')+' 완료 기준')
            elif t.startswith('detail:'):needs.append(names.get(t.split(':',1)[1],'해당 기능')+' 구현 방법')
        if pending_batch(state):
            add('proposal_pending','아직 확정할 필수 항목: '+', '.join(needs)+'.','검토 대기 중인 제안을 확인하고 승인하거나, 원하는 조건을 직접 알려 주세요.')
        elif h['proposal_generation_status']=='failed':
            add('proposal_failed','필수 항목 제안 검증을 완료하지 못했어요: '+', '.join(needs)+'.','“부족한 부분을 제안해 줘”라고 다시 요청하거나 직접 조건을 알려 주세요.')
        else:
            add('proposal_needed','아직 확정할 필수 항목: '+', '.join(needs)+'.','해당 조건을 직접 알려 주거나 “부족한 부분을 제안해 줘”라고 요청해 주세요.')
    if h['status']!='ready' and not result:
        add('confirmation_required','아직 최종 인계 조건이 충족되지 않았어요.','요구사항의 부족한 부분을 다시 검토해 주세요.')
    return result


# 원문 검증과 필수 정보 충족 여부에 따른 요구사항 인계 상태를 표시한다.
def handoff_message(template,state):
    h=handoff_status(template,state)
    if h['status']=='ready':
        message='필수 요구사항이 확정되었고 원문 검증도 완료됐어요. 요구사항 기준으로 기획서 생성 및 후속 작업 인계가 가능해요.'
        deferred=h.get('deferred_technology_areas',[])
        if deferred:
            message+='\n구현 기술 중 '+', '.join(ROLE_LABELS.get(role,role) for role in deferred)+'은 명시적으로 결정을 유보한 미정 사항으로 남아 있어요.'
        return message
    return '아직 최종 요구사항 정리를 완료하지 못했어요.\n'+'\n'.join(x['reason']+' '+x['next_action'] for x in blocker_details(template,state))


# 문서 생성 또는 승인을 보류한 이유와 다음 조치를 안내한다.
def blocked_document_message(template,state,*,approve=False):
    action='기획서 승인을 보류했어요.' if approve else '기획서 생성을 보류했어요.'
    return action+'\n'+'\n'.join(x['reason']+' '+x['next_action'] for x in blocker_details(template,state))



_FIELD_LABELS = {
    'project_name':'프로젝트명','team_name':'팀명','team_members':'팀원','written_on':'작성일','summary':'개요',
    'target_users':'대상 사용자','usage_context':'이용 상황','current_method':'현재 방식','pain_points':'문제점','evidence':'근거',
    'expected_change':'목표','metrics':'성공 지표','name':'이름','current_value':'현재값','target_value':'목표값',
    'measurement_method':'측정 방법','measurement_timing':'확인 시점','area':'기술 영역','choice':'확정 기술','reason':'선택 이유',
    'origin':'결정 출처','screen_or_step':'화면·단계','displayed_information':'표시 정보','input_fields':'입력 항목',
    'user_action':'사용자 행동','next_screen':'다음 화면','related_features':'관련 기능','purpose':'용도','source':'출처',
    'format_and_structure':'형식·구조','required':'필수 여부','condition':'조건','system_response':'시스템 대응',
    'user_guidance':'사용자 안내','recovery':'복구 방법','eligibility_and_permissions':'이용 권한',
    'behavior_and_state_changes':'동작 정책','exceptions':'예외 처리','open_considerations':'추가 고려 사항',
    'storage_and_management':'보관 정책','input_validation':'입력 검증','error_and_integrity_handling':'무결성 정책',
    'stage':'단계','schedule':'일정','owner':'담당','deliverable':'산출물','completion_criteria':'완료 기준',
    'milestones':'일정 및 담당','pre_launch_checks':'출시 전 확인','post_launch_checks':'출시 후 확인',
    'glossary_and_references':'용어 및 참고 자료','definition':'정의','url':'참고 링크',
}


# 값이 있는 섹션 필드만 사용자용 표시 행으로 구성한다.
def section_lines(title, value, *, names=None, input_validation=None):
    names=names or {}
    if value is None or value=='' or value==[] or value=={}:return []
    if isinstance(value,dict):
        lines=[]
        for k,v in value.items():
            if k=='id':continue
            if k=='required' and v is None and 'purpose' in value:
                from core.data_requirement_read import required_display
                v=required_display(value, input_validation)
            if k=='related_features':v=[names.get(i,i) for i in v]
            if k=='origin':v={'explicit':'사용자 확정','approved':'제안 승인'}.get(v,v)
            lines.extend(section_lines(_FIELD_LABELS.get(k,k),v,names=names,input_validation=input_validation))
        return [title,*['  '+line for line in lines]] if lines else []
    if isinstance(value,list):
        if all(isinstance(v,dict) for v in value):
            lines=[]
            for i,v in enumerate(value,1):
                identity=next((k for k in ('name','screen_or_step','area','condition','stage') if v.get(k)),None)
                label=v.get(identity) if identity else str(i)
                
                
                
                detail={k:item for k,item in v.items() if k!=identity}
                if 'purpose' in v and 'required' in v and v['required'] is None:
                    from core.data_requirement_read import required_display
                    detail['required'] = required_display(v, input_validation)
                lines.extend(section_lines(str(i)+'. '+str(label),detail,names=names,input_validation=input_validation))
            return [title,*lines] if lines else []
        return [title+': '+', '.join(str(v) for v in value)]
    if type(value) is bool:value='예' if value else '아니요'
    return [title+': '+str(value)]


# 기능 이름·동작·완료 기준과 출시 포함 상태를 표시한다.
def format_feature(f):
    lines=[f"\n{f['name']} ({'출시 포함' if f['included_in_release'] is True else '출시 제외' if f['included_in_release'] is False else '출시 미정'})"]
    if f.get('priority'):lines.append('우선순위: '+f['priority'])
    if f['behavior_and_value']:lines.append('동작: '+f['behavior_and_value'])
    if f['done_criteria']:
        lines.append('완료 기준:')
        lines.extend('  - '+c for c in f['done_criteria'])
    return lines


# 확정 또는 검증 미완료 상태를 구분해 현재 요구사항을 표시한다.
def requirements_message(template,state):
    doc=template.export(state);scope=doc['release_scope'];names={f['id']:f['name'] for f in scope['features']}
    if not state.cells:return '저장된 요구사항이 없어요.'
    lines=['현재 정리된 요구사항 (검증 미완료)' if state.source_review_status != 'verified' else '현재 확정된 요구사항']
    lines+=section_lines('프로젝트 개요',doc['overview'],names=names)
    lines+=section_lines('대상 사용자 및 문제',doc['user_problem'],names=names)
    lines+=section_lines('목표 및 성공 지표',doc['goals'],names=names)
    for f in scope['features']:lines.extend(format_feature(f))
    for k,title in [('out_of_scope','출시 제외'),('supported_platforms','제공 환경'),('project_type','프로젝트 유형'),('tech_stack','확정 기술'),('service_components_and_integrations','구성 및 외부 연동'),('access_install_and_run','접근·실행 방법')]:
        lines+=section_lines(title,scope[k],names=names)
    ux=doc['user_experience']
    for k,title in [('flow','사용 흐름'),('screens','화면 구성'),('design_links','디자인 참고 링크')]:lines+=section_lines(title,ux[k],names=names)
    lines+=section_lines('기능 정책 및 예외',doc['policies'],names=names)
    lines+=section_lines('데이터 항목',doc['data_rules']['fields'],names=names,input_validation=doc['data_rules']['input_validation'])
    for k,title in [('storage_and_management','보관 정책'),('input_validation','입력 검증'),('error_and_integrity_handling','무결성 정책')]:lines+=section_lines(title,doc['data_rules'][k],names=names)
    lines+=section_lines('출시 계획 및 검증',doc['release_plan'],names=names)
    return '\n'.join(lines)


# 개발자용 명령 결과를 내부 경로 노출을 줄인 사용자용 응답으로 구성한다.
def external_message(command, raw, template, before, state, requirements_path):
    name=command.split(' ',1)[0]
    if name=='/state':return requirements_message(template,state)
    if name=='/handoff':
        from document.document_flow import document_status
        msg=handoff_message(template,state)
        status=document_status(requirements_path)['status']
        doc_label={'pending':'기획서 초안은 생성됐으며 최종 승인 대기 중이에요.','approved':'현재 기획서는 최종 승인됐어요.','missing':'아직 기획서는 생성되지 않았어요.','stale':'기존 기획서는 최신 요구사항과 일치하지 않아요.'}.get(status)
        return msg+('\n'+doc_label if doc_label else '')
    if name=='/suggestions':return proposals_message(template,state)
    if name=='/questions':
        from questions.question_display import deferred_message
        active=('답변이 필요한 질문이에요.\n'+ '\n'.join(f"{q['number']}. {q['text']}" for q in question_rows(state)) if state.questions else '답변할 질문이 없어요.')
        return active+'\n'+deferred_message(state)
    if name=='/question-history':
        latest={e.token:e for e in state.required_answer_history}
        labels={'answered':'답변 완료','partial':'일부 답변','deferred':'보류','reopened':'다시 열림','cancelled':'종료','superseded':'대체됨'}
        lines=[];seen=set()
        for e in latest.values():
            if e.question.id in seen:continue
            seen.add(e.question.id)
            try:text=question_text(state,e.question)
            except (KeyError,TypeError,AttributeError):text=e.question.text or '이전 질문'
            lines.append(f"{len(lines)+1}. {labels.get(e.status,e.status)}: {text}")
        for q in state.deferred_questions:
            if q.id not in seen:lines.append(f'{len(lines)+1}. 보류: {question_text(state,q)}')
        return '\n'.join(lines) or '저장된 이전 질문이 없어요.'
    if name=='/pending-inputs':
        rows=[r for r in state.input_requests if r.status=='pending']
        return '\n'.join(f'{i}. [{r.id}] {r.text}' for i,r in enumerate(rows,1))+'\n다시 처리하거나 철회할 요청을 지정해 주세요.' if rows else '처리하지 못한 요청이 없어요.'
    if name=='/withdraw-input':
        return '해당 요청을 철회했어요. 확정 요구사항은 유지했어요.' if before.input_requests!=state.input_requests else '철회할 요청이 없거나 이미 처리됐어요.'
    if name=='/document-status':
        from document.document_flow import document_status
        status=document_status(requirements_path)['status']
        return {'missing':'아직 기획서가 생성되지 않았어요. 기획서를 만들어 달라고 요청해 주세요.',
                'stale':'요구사항 또는 문서가 변경됐어요. 최신 기획서를 다시 생성해 주세요.',
                'pending':'최신 기획서가 생성됐어요. 내용을 확인한 후 승인해 주세요.',
                'approved':'최신 기획서가 승인됐어요.'}.get(status,'기획서 상태를 확인하지 못했어요.')
    
    return raw


# 실제 저장·검토·제안 결과를 종합해 성공·보류·실패 메시지를 만든다.
def gpt_usage_limit_message(reason, *, retry_input_id=None):
    limit = 'HTTP 시도 한도' if reason == 'http_attempt_limit' else '토큰 한도'
    recovery = (f'다시 연 뒤 /retry-input {retry_input_id}로 이어서 처리해 주세요.'
                if retry_input_id else '같은 프로젝트를 다시 열고 요청을 다시 보내 주세요.')
    return f'현재 실행의 GPT {limit}에 도달했어요. {recovery}'


# 변경 결과와 현재 검토 상태를 사용자에게 표시할 메시지로 구성한다.
def result_message(template,before,result,command=None):
    state=result.state;changed=template.export(before)!=template.export(state)
    name=(command or '').split(' ',1)[0]
    if result.usage_limit:
        message = gpt_usage_limit_message(result.usage_limit, retry_input_id=result.retry_input_id)
        if changed:
            return '요구사항을 저장했어요. 후속 AI 제안은 보류됐어요. ' + message, 'success'
        return '기존 저장 내용은 유지했어요. ' + message, 'blocked'
    if result.input_rejected or result.review_blocked:
        message = '이번 요청의 의미 또는 변경 범위를 확인하지 못했어요. '
        message += ('일부 내용이 저장되었지만 이번 변경은 검증 완료로 확정할 수 없어요.' if changed else '기존 저장 내용은 유지했어요.')
        if any(r.status == 'pending' for r in state.input_requests):
            message += ' 처리하지 못한 요청을 확인해 다시 처리하거나 철회할 수 있어요.'
        message += '\n' + verification_next_action(state)
        return message, 'failed'
    if result.awaiting_clarification:
        questions=[q for q in state.questions if q.id in result.clarification_question_ids]
        return ('확인할 사항이 있어요. 다음 질문에 답변해 주세요.\n'
                +'\n'.join(f'{i}. {question_text(state,q)}' for i,q in enumerate(questions,1))), 'blocked'
    if result.blocking_reviews and not result.saved:
        msg='요청을 완료하지 못했어요. 기존 확정 요구사항은 유지했어요.' if not changed else '요청의 일부만 처리했어요.'
        if name in ('/approve','/reject'):msg+=' 제안이 이미 결정되었거나 현재 내용과 일치하지 않을 수 있어요. 최신 제안 목록을 확인해 주세요.'
        elif name=='/resume':msg+=' 다시 열 수 있는 질문을 확인해 주세요.'
        elif name=='/propose':msg+=' 필수 정보와 제안 검토 상태를 확인해 주세요.'
        return msg,'failed'
    lines=[]
    
    
    previous_questions={q.id for q in before.questions+before.deferred_questions}
    remaining_questions={q.id for q in state.questions+state.deferred_questions}
    answered={e.question.id for e in state.required_answer_history[len(before.required_answer_history):]
              if e.status=='answered' and e.question.id in previous_questions
              and e.question.id not in remaining_questions}
    if answered:
        lines.append(f'답변을 확인하고 질문 {len(answered)}개를 해소했어요.')
        if not changed:
            lines.append('기존 확정 요구사항은 유지했어요.')
    old_invalidated={(b.id,i) for b in before.advisory_batches for i in b.invalidated_items}
    new_invalidated={(b.id,i) for b in state.advisory_batches for i in b.invalidated_items}
    if new_invalidated-old_invalidated:
        lines.append(f'현재 요구사항에 더 이상 적용되지 않는 제안 {len(new_invalidated-old_invalidated)}개를 검토 목록에서 제외했어요.')
    previous_requests={r.id:r.status for r in before.input_requests}
    withdrawn=[r for r in state.input_requests if r.status=='withdrawn'
               and previous_requests.get(r.id)=='pending']
    if withdrawn:
        lines.append(f'처리하지 못한 요청 {len(withdrawn)}개를 철회했어요.')
    if name in ('/approve','/reject'):
        
        old_decisions={(b.id,i) for b in before.advisory_batches for i in (b.selected if name=='/approve' else b.rejected_items)}
        new_decisions={(b.id,i) for b in state.advisory_batches for i in (b.selected if name=='/approve' else b.rejected_items)}
        count=len(new_decisions-old_decisions)
        if count:lines.append(f'제안 {count}개를 '+('승인했어요.' if name=='/approve' else '반려했어요.'))
        elif before.advisory_batches!=state.advisory_batches:
            lines.append('제안 내용을 다시 검토했어요. 변경된 제안은 아직 승인하지 않았어요. 확인 후 다시 결정해 주세요.')
        else:lines.append('이번 요청으로 확정된 제안은 없어요.')
    elif name=='/defer':lines.append('질문을 보류했어요.' if before.questions!=state.questions else '보류할 질문이 없어요.')
    elif name=='/resume':lines.append('질문을 다시 열었어요.' if before.questions!=state.questions else '질문의 현재 상태를 확인했어요.')
    elif changed:lines.append('입력하신 요구사항을 검증하고 저장했어요.')
    elif result.replay:lines.append('이미 읽은 원문이에요.')
    elif not answered and result.source_review_verified and result.request_verified:
        lines.append('이미 반영된 내용으로 확인했어요. 기존 확정 요구사항은 유지했어요.')
    elif name == '/propose' and any(batch.status == 'empty' and batch.recommendation_request
                                    for batch in state.advisory_batches[len(before.advisory_batches):]):
        lines.append('요청한 범위를 검토했어요. 제안할 개선 후보가 없어요.')
    elif not answered and not state.questions and not pending_batch(state):lines.append('새로 반영할 요구사항은 없어요.' if name!='/propose' else '새로 제안할 필수 항목이 없어요.')
    if state.questions:
        lines.append(question_text(state,state.questions[0]))
    elif pending_batch(state):
        lines.append(proposals_message(template,state))
    
    
    
    previous_deferred={q.id:q for q in before.deferred_questions}
    newly_deferred=[q for q in state.deferred_questions
                    if q.id not in previous_deferred or q!=previous_deferred[q.id]]
    if newly_deferred:
        lines.append('보류된 확인 질문이에요. 지금 답변하거나 나중에 결정할 수 있어요.')
        lines.extend(f'{i}. {question_text(state,q)}' for i,q in enumerate(newly_deferred,1))
    if result.blocking_reviews or result.advisory_reviews:
        details=blocker_details(template,state)
        if details:lines.extend(x['reason']+' '+x['next_action'] for x in details)
    if not lines:lines.append('요청을 확인했어요.')
    status='blocked' if (result.blocking_reviews or name=='/approve' and not changed and pending_batch(state)) else 'success'
    return '\n'.join(dict.fromkeys(lines)),status


# 실제 존재하는 JSON·Word·PDF의 경로와 최신·승인 상태를 반환한다.
def artifact_rows(project,state):
    from document.document_flow import document_paths, document_status
    requirements=project.output_path.resolve()
    docx,pdf,_=document_paths(requirements)
    status=document_status(requirements)
    handoff=handoff_status(project.template,state)['status']

    # 산출물의 실제 경로와 최신성 및 상태 정보를 만든다.
    def row(kind,path,available,*,current,status_value):
        resolved=path.resolve()
        return {'type':kind,'filename':resolved.name,'path':str(resolved),
                'file_uri':resolved.as_uri(),'available':bool(available),
                'current':bool(current),'status':status_value}

    document_current=status['status'] in ('pending','approved')
    return [
        row('json',requirements,requirements.is_file(),current=requirements.is_file(),
            status_value='confirmed' if handoff=='ready' else 'draft'),
        row('docx',docx,docx.is_file(),current=document_current and docx.is_file(),
            status_value=status['status']),
        row('pdf',pdf,pdf.is_file(),current=document_current and pdf.is_file(),
            status_value=status['status']),
    ]


# 메시지와 작업별 결과·질문·제안·문서·산출물을 공통 호출 응답으로 묶는다.
def chat_payload(project,state,message,actions):
    from document.document_flow import document_status
    h=handoff_status(project.template,state)
    return {'message':message,'actions':actions,'handoff_status':h['status'],
            'initial_registration':{'status':state.initial_input_status,
                'document_id':state.initial_document_id,'template_version':state.initial_template_version,
                'registered_at':state.initial_registered_at,'analysis_status':state.initial_analysis_status},
            'chat_enabled':state.initial_input_status in ('accepted','legacy'),
            'blockers':blocker_details(project.template,state),
            'questions':question_rows(state),'deferred_questions':[{'question_id':q.id,'text':question_text(state,q)} for q in state.deferred_questions], 'proposals':proposal_rows(project.template,state),
            'requirements':project.template.export(state),
            'requirements_sha256':h['requirements_sha256'],
            'document':document_status(project.output_path),
            'artifacts':artifact_rows(project,state)}
