# 명확한 자연어 관리 요청을 CLI 명령으로 변환하고 제안 선택 대상을 확인한다.

from __future__ import annotations
import re


_END = r'(?:해\s*(?:줘|주세요|줄래|주라)|할게|합니다|해|줘|주세요|해요)'
_READ = r'(?:보여\s*(?:줘|주세요|줄래)|알려\s*(?:줘|주세요|줄래)|확인\s*해\s*(?:줘|주세요)|조회\s*해\s*(?:줘|주세요))'
DIRECT = (
 (r'(?:지금까지\s*정리한\s*|현재\s*|확정된\s*)?요구사항(?:\s*목록)?(?:을|를|이|도)?\s*'+_READ, '/state'),
 (r'(?:요구사항\s*정리(?:가|는)?\s*(?:다\s*)?(?:끝났어|완료됐어|완료되었어)|기획\s*(?:이|은)?\s*다\s*끝났어|인계\s*가능한지\s*확인해\s*줘)', '/handoff'),
 (r'(?:답변해야\s*할|남아\s*있는)\s*질문\s*(?:있어|있나요|있는지\s*확인해\s*줘|있는지\s*알려\s*줘)', '/questions'),
 (r'(?:(?:이전|이전에|예전에)\s*)?(?:보류한|보류된|이전)\s*질문(?:\s*목록)?(?:을|를|도)?\s*(?:다시\s*)?'+_READ, '/question-history'),
 (r'(?:미해결\s*입력|미처리\s*(?:입력|요청)|처리하지\s*못한\s*요청|실패한\s*요청)(?:\s*목록)?(?:을|를|도)?\s*'+_READ, '/pending-inputs'),
 (r'(?:내가\s*입력한\s*|저장된\s*|기존\s*)?원문(?:\s*목록)?(?:을|를|도)?\s*'+_READ, '/sources'),
 (r'(?:원문\s*)?(DOC-\d{6,})(?:을|를|도)?\s*'+_READ, '/source'),
 (r'(?:(?:현재\s*)?확정된\s*요구사항(?:을\s*바탕으로|으로)\s*)?(?:기획서|기획서\s*초안)(?:을|를|도)?\s*(?:다시\s*)?(?:만들어\s*(?:줘|주세요)|생성\s*'+_END+r'|작성\s*'+_END+r')', '/generate-document'),
 (r'기획서(?:가|는)?\s*(?:만들어졌어|생성됐어|생성되었어)', '/document-status'),
 (r'(?:현재\s*|최신\s*)?(?:기획서|문서)(?:의)?\s*(?:승인\s*)?상태(?:를|도|는)?\s*'+_READ, '/document-status'),
 (r'(?:전체\s*요구사항|요구사항\s*전체)(?:를|을|도)?\s*'+_READ, '/state'),
 (r'(?:현재\s*|최신\s*)?기획서(?:를|을)?\s*(?:최종\s*)?승인\s*'+_END, '/approve-document'),
 (r'(?:이|현재|방금\s*나온)?\s*질문(?:은|을|에)?\s*(?:나중에\s*답변할게|보류\s*'+_END+r')', '/defer'),
)
_DECISION = re.compile(r'(?P<target>.+?)\s*(?P<verb>승인|반려)\s*'+_END+r'$', re.I)
_ID = re.compile(r'(?:P\d{4,}|[CTEDLSPF]\d+)', re.I)
_ORD = re.compile(r'(\d+)\s*번(?:째)?|첫\s*번째|두\s*번째|세\s*번째|네\s*번째|다섯\s*번째')
_NUMS = {'첫번째':1,'두번째':2,'세번째':3,'네번째':4,'다섯번째':5}


# 관리 명령 비교에 필요한 문장 끝과 공백을 정리한다.
def _clean(text):
    return text.strip().rstrip('.!?。！？').strip()


# 사용자가 지정한 순번 표현을 제안 목록의 숫자 위치로 변환한다.
def ordinal(text):
    m = _ORD.search(text)
    if m:
        return int(m.group(1)) if m.group(1) else _NUMS[re.sub(r'\s+', '', m.group())]
    return None


# 명확한 자연어 관리 의도를 CLI 명령 또는 대상 확인용 내부 표시로 변환한다.
def natural_intent(text):
    text = _clean(text)
    for pattern, command in DIRECT:
        if match := re.fullmatch(pattern, text, re.I):
            return command + ' ' + match.group(1).upper() if command == '/source' else command
    if (m := _DECISION.fullmatch(text)):
        t = m.group('target')
        
        if (re.fullmatch(r'(?:(?:P\d{4,}\s*)?(?:[CTEDLSPF]\d+(?:\s*[,·와과및]\s*[CTEDLSPF]\d+)*)?|P\d{4,})(?:\s*(?:을|를|은|만))?', t, re.I)
            or re.fullmatch(r'(?:모든|전체|방금|이번|현재|이|그|해당|앞의)\s*(?:AI\s*)?제안(?:\s*(?:항목|내용|전체|전부))?(?:을|를|은|만)?', t)
            or re.fullmatch(r'(?:AI\s*)?제안(?:\s*(?:전부|전체|모두))?(?:을|를|은|만)?', t)
            or re.fullmatch(r'.{1,80}?\s*(?:관련\s*제안|AI\s*제안|제안만)(?:의?\s*(?:항목|내용))?(?:을|를|은|만)?', t) and not re.search(r'관리자가|직원이|사용자가|시스템이', t)
            or re.fullmatch(r'.{1,80}?\s*제안(?:을|를|은|만)?', t) and not re.search(r'신청|요청|서비스|시스템|기능을|관리자가|직원이|사용자가', t)
            or ordinal(t) is not None and re.fullmatch(r'.{0,35}?(?:제안|항목)(?:을|를|은|만)?', t)):
            return '@resolve'
    if re.fullmatch(r'(?:보류한\s*|보류된\s*|이전\s*|해당\s*|현재\s*)?(?:(?:Q\d{4,})\s*)?질문(?:을|를|은|도)?\s*(?:다시\s*(?:열어\s*(?:줘|주세요)|활성화\s*'+_END+r')|재개\s*'+_END+r')', text, re.I):
        return '@resolve'
    if re.fullmatch(r'(?:보류한\s*|보류된\s*|이전\s*|해당\s*|현재\s*)?(?:(?:Q\d{4,})\s*)?질문(?:을|를|은|에)?\s*(?:이제\s*|지금\s*)?답변\s*(?:할게|하겠습니다|할래|해\s*(?:줄게|볼게)|하러\s*왔어)', text, re.I):
        
        
        return '@resolve'
    if re.fullmatch(r'(?:실패한\s*|미해결\s*|미처리\s*|이전\s*|해당\s*|방금\s*)?(?:I\d{4,}\s*)?(?:요청|입력)(?:을|를|은)?\s*(?:다시\s*(?:처리|실행)\s*'+_END+r'|재시도\s*'+_END+r'|철회\s*'+_END+r'|취소\s*'+_END+r')', text, re.I) and re.search(r'실패|미해결|미처리|I\d{4,}|이전|해당|방금',text,re.I):
        return '@resolve'
    return None


# 현재 보이는 제안 ID와 항목 순서를 저장해 후속 선택의 기준으로 사용한다.
def proposal_snapshot(state):
    from proposals.proposal_flow import pending_batch, active_items, digest
    batch = pending_batch(state)
    if not batch:
        return None
    
    return (batch.id, {i:digest(v.model_dump(mode='json') if hasattr(v,'model_dump') else v)
                       for i,_,v in active_items(batch)})


# 자연어 승인·반려·재개 요청의 실제 대상을 확인하고 불명확하면 실행하지 않는다.
def resolve_natural(text, state, template, *, initial_proposals=None):
    from proposals.proposal_flow import pending_batch, active_items
    text = _clean(text)
    command = natural_intent(text)
    if command != '@resolve':
        return command, None
    if m := _DECISION.fullmatch(text):
        target = m.group('target').strip(); verb = 'approve' if m.group('verb')=='승인' else 'reject'
        batch = pending_batch(state)
        if not batch:
            return None, '현재 검토 대기 중인 제안이 없어요. 먼저 부족한 부분을 제안해 달라고 요청해 주세요.'
        items = active_items(batch); ids = [i for i,_,_ in items]
        bid = re.findall(r'(?<![A-Za-z0-9])P\d{4,}(?!\d)', target, re.I)
        if bid and (len(set(x.upper() for x in bid)) != 1 or bid[0].upper()!=batch.id):
            return None, '지정한 제안은 현재 검토할 수 없어요. 최신 제안 목록을 확인해 주세요.'
        explicit = [x.upper() for x in re.findall(r'(?<![A-Za-z0-9])[CTEDLSPF]\d+(?!\d)', re.sub(r'P\d{4,}', '', target, flags=re.I),re.I)]
        if explicit:
            selected = explicit
        elif re.search(r'모든|전체|전부|모두',target) or bid:
            selected = ids
        elif ordinal(target) is not None:
            index = ordinal(target)
            visible = list(initial_proposals[1]) if initial_proposals and initial_proposals[0]==batch.id else ids
            selected = [visible[index-1]] if 1<=index<=len(visible) else []
        else:
            features = {f['id']:f['name'] for f in template.export(state)['release_scope']['features']}
            # 관련 제안 앞에 명시된 정확한 기능 이름만 사용하고 변경 대상을 유사한 이름으로 추측하지 않는다.
            name = re.sub(r'\s*(?:관련\s*)?(?:AI\s*)?제안(?:의?\s*(?:항목|내용))?(?:을|를|은|만)?$', '',target).strip()
            names = [name] if name in features.values() else re.split(r'\s*(?:,|와\s+|과\s+|및\s+)\s*',name)
            selected = [i for i,k,v in items if k=='C' and features.get(v.feature_id) in names] if all(n in features.values() for n in names) else []
            if not selected and len(name)>=4:
                
                
                matches=[]
                for item,kind,value in items:
                    if kind not in ('T','D'):
                        continue
                    choice=value.choice.strip()
                    if choice==name or (choice.startswith(name) and re.match(r'^(?:\s|과|와|및|[(/·])',choice[len(name):])):
                        matches.append(item)
                if len(matches)==1:
                    selected=matches
            if not selected and len(items)==1 and re.fullmatch(r'(?:이|그|해당|방금|이번|현재)?\s*(?:AI\s*)?제안(?:을|를|은|만)?',target):
                selected = ids
        if not selected or len(set(selected))!=len(selected) or set(selected)-set(ids):
            return None, '어떤 제안을 결정할지 명확하지 않아요. 제안 목록에서 번호나 기능명을 지정해 주세요.'
        snapshot = proposal_snapshot(state)
        if verb=='approve' and (not initial_proposals or snapshot[0]!=initial_proposals[0] or any(snapshot[1].get(i)!=initial_proposals[1].get(i) for i in selected)):
            return None, '이번 요청에서 새로 생성되거나 변경된 제안이에요. 내용을 먼저 확인한 뒤 별도로 승인해 주세요.'
        return f'/{verb} {batch.id} '+','.join(selected), None
    if re.search(r'질문',text):
        known = list(state.deferred_questions)
        for entry in reversed(state.required_answer_history):
            if entry.status=='deferred' and entry.question.id not in {q.id for q in known}:
                
                latest=next((e for e in reversed(state.required_answer_history) if e.token==entry.token),None)
                if latest is entry: known.append(entry.question)
        qids = [q.id for q in known]
        matches = re.findall(r'Q\d{4,}',text,re.I)
        if matches:
            if len(matches)==1 and matches[0].upper() in qids:
                return '/resume '+matches[0].upper(),None
        elif len(qids)==1:
            return '/resume '+qids[0],None
        return None,'다시 열 질문을 하나 지정해 주세요. 보류된 질문 목록을 먼저 확인할 수 있어요.'
    requests=[r for r in state.input_requests if r.status=='pending']
    matches=re.findall(r'I\d{4,}',text,re.I)
    chosen = [r for r in requests if r.id==matches[0].upper()] if len(matches)==1 else requests if not matches else []
    if len(chosen)!=1:
        return None,'처리하지 못한 요청 목록을 확인하고 다시 처리하거나 철회할 요청을 하나 지정해 주세요.'
    verb='withdraw-input' if re.search(r'철회|취소',text) else 'retry-input'
    return f'/{verb} {chosen[0].id}',None
