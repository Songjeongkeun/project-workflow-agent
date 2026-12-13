# 사용자 입력을 조회·제안·관리 명령으로 분류한다. 실제 작업 실행은 다른 처리기에 맡긴다.

# 사용자 입력을 분석해 어떤 작업을 해야 하는지 판단 O. 실제 작업 실행 X.

from __future__ import annotations
import re
from core.natural_commands import natural_intent
from core.read_queries import query_command, query_spec, shared_read_objects

# 개발자용. 지원하는 CLI 목록(질문/제안/상태/원문 조회, 대기 입력 및 질문 관리, AI 제안/승인/반려, 문서 생성/내보내기/요약)
CLI_COMMANDS = frozenset({
    'questions', 'question-history', 'suggestions', 'state', 'sources', 'source',
    'pending-inputs', 'retry-input', 'retry-initial', 'withdraw-input', 'resume', 'defer',
    'propose', 'approve', 'reject', 'document-status', 'approve-document',
    'generate-document', 'export', 'brief', 'handoff',
})

_NO_ARGS = CLI_COMMANDS - {'source','retry-input','withdraw-input','resume','approve','reject'}
COMMAND_HELP = ('사용 가능한 명령: /load 파일경로, /sources, /source 문서ID, /questions, /question-history, '
    '/pending-inputs, /retry-input I번호, /retry-initial, /withdraw-input I번호, /resume Q번호, /defer, /propose, '
    '/suggestions, /approve 제안ID, /reject 제안ID, /state, /export, /brief, /handoff, '
    '/generate-document, /document-status, /approve-document, /edit 요구사항, /new 요구사항, /exit')


# 슬래시 명령의 이름과 인자 형식을 검사해 잘못된 명령이 요구사항으로 저장되지 않게 한다.
def slash_command_error(text: str, *, interactive: bool = False) -> str | None:
    raw = text.strip()
    if not raw.startswith('/'):
        return None
    match = re.fullmatch(r'/([a-z-]+)(?:[ \t]+([^\n\r]+))?', raw, re.I)
    if match:
        name, arg = match.group(1).lower(), match.group(2)
        if name in _NO_ARGS and arg is None:
            return None
        if name in ('edit','new') and arg and arg.strip():
            return None
        if interactive and ((name in ('exit','help') and arg is None) or (name=='load' and arg and arg.strip())):
            return None
        patterns = {'source':r'DOC-[0-9]{6,}', 'retry-input':r'I\d{4,}', 'withdraw-input':r'I\d{4,}',
                    'resume':r'(?:Q\d{4,}|[a-z]+(?::(?:FEAT-\d{3,}|Q\d{4,}))?)',
                    'approve':r'P\d{4,}(?:\s+[A-Z]\d+(?:,[A-Z]\d+)*)?',
                    'reject':r'P\d{4,}(?:\s+[A-Z]\d+(?:,[A-Z]\d+)*)?'}
        if name in patterns and arg and re.fullmatch(patterns[name], arg, re.I):
            return None
    
    if re.match(r'^/(?:edit|new)\s+\S', raw, re.I):
        return None
    return '지원하지 않는 명령 또는 잘못된 명령 형식이야. /help로 확인해 줘.'

# 형태가 분명한 짧은 자연어를 CLI 명령으로 바꾸는 정규식 목록(ex. 보여줘, 알려줘 -> /questions)
_SIMPLE_NATURAL = (
    (re.compile(r'^(?:(?:지금까지\s*나온|현재|지금)\s*)?(?:질문\s*목록|남은\s*질문|질문)(?:을|도|은)?\s*(?:보여줘|알려줘|조회해줘|확인해줘)[.!?\s]*$'), '/questions'),
    (re.compile(r'^(?:이전\s*)?(?:질문\s*이력|질문\s*기록)(?:을|도|은)?\s*(?:보여줘|알려줘|조회해줘|확인해줘)[.!?\s]*$'), '/question-history'),
    (re.compile(r'^(?:현재\s*)?(?:제안\s*목록|보완\s*제안\s*목록)(?:을|도)?\s*(?:보여줘|알려줘|조회해줘)[.!?\s]*$'), '/suggestions'),
    (re.compile(r'^(?:기획서|문서)(?:의)?\s*(?:승인\s*상태|상태)(?:를|도)?\s*(?:보여줘|알려줘|확인해줘)[.!?\s]*$'), '/document-status'),
    (re.compile(r'^(?:(?:기획서|요구사항)(?:에서|의)\s*)?(?:부족한\s*(?:부분|기능|점)|보완할\s*(?:부분|점|기능))(?:을|도)?\s*(?:찾아줘|검토해줘|알려줘|제안해줘)[.!?\s]*$'), '/propose'),
)
# 그리고와 같은 접속사를 기준으로 복합 요청을 나눔
_SPLIT = re.compile(r'\s*(?:,?\s*그리고\s+|,?\s*그다음\s+|,?\s*다음에\s+|(?<=고),?\s+|(?<=한)\s+다음(?:에)?,?\s+|(?<=준)\s+다음(?:에)?,?\s+)')


# 해, 줘와 같은 문장은 명령으로 해석 -> 자연어 요청이 명령형 문장으로 끝나는지 확인할 정규힉
_REQUEST_END = re.compile(
    r'(?:보여\s*줘|알려\s*줘|조회\s*해\s*줘|확인\s*해\s*줘|'
    r'찾아\s*줘|검토\s*해\s*줘|제안\s*해\s*줘|'
    r'생성\s*해\s*줘|추천\s*해\s*줘|정리\s*해\s*줘)'
    r'[.!?\s]*$'
)
# 조회 의도 판단
_READ_VERB = re.compile(r'(?:보여|알려|조회|확인|정리)')
# AI 보완 제안 의도 판단
_PROPOSE_VERB = re.compile(r'(?:찾아|검토|제안|추천|생성)')

# 자연어로 입력된 조회/제안 요청을 인식해서 그거에 맞는 CLI 명령어 문자열로 변환해주는 함수
# 요구사항을 변경하지 않는 명확한 조회·제안 요청만 관리 명령으로 분류한다.
def _natural_command(text: str) -> str | None:
    if not _REQUEST_END.search(text):
        return None
    if re.search(r'질문', text) and _READ_VERB.search(text) and not re.search(r'제안|보완|부족|수정|변경|삭제|승인|반영', text):
        if re.search(r'이력|기록|답변\s*내역', text):
            return '/question-history'
        return '/questions'
    if re.search(r'제안|보완', text) and re.search(r'목록|이력|기존\s*제안', text) and _READ_VERB.search(text) and not re.search(r'생성|새로\s*만들|추가\s*제안|수정|변경|삭제|승인|반영', text):
        return '/suggestions'
    if (re.search(r'제안|보완|부족', text) and _PROPOSE_VERB.search(text)
            and not re.search(r'제안\s*목록|제안\s*이력|수정|변경|삭제|승인|반영', text)):
        return '/propose'
    return None

# CLI, 자연어를 받아 Python 규칙으로 CLI 명령어 반환(command_for() > 필요 시 _natural_command())
# CLI 또는 짧고 명확한 자연어 입력을 표준 명령으로 바꾸며 불명확한 승인 의도는 추측하지 않는다.
def command_for(text: str, *, is_proposal_request=None) -> str | None:
    raw = text.strip()
    if not raw:
        return None
    if raw.startswith('/'):
        if slash_command_error(raw):
            return None
        match = re.match(r'^/([a-z-]+)(?:\s|$)', raw, re.I)
        if match and match.group(1).lower() in CLI_COMMANDS:
            argument = raw[match.end(1):].strip()
            return '/' + match.group(1).lower() + (' '+argument if argument else '')
        return None
    if len(raw) > 160 or '\n' in raw:
        return None
    if intent := natural_intent(raw):
        return intent
    if re.fullmatch(r'(?:(?:현재|기존|지금|대기\s*중인)\s*)?(?:AI\s*)?제안(?:\s*목록)?(?:을|를|도)?\s*(?:보여\s*줘|알려\s*줘|조회\s*해\s*줘)[.!?\s]*',raw):
        return '/suggestions'
    for pattern, action in _SIMPLE_NATURAL:
        if pattern.fullmatch(raw):
            return action
    if query := query_command(raw):
        return query
    from proposals.proposal_policy import explicit_recommendation
    if explicit_recommendation(raw):
        return '/propose'
    generalized = _natural_command(raw)
    if generalized:
        return generalized
    if is_proposal_request and is_proposal_request(raw):
        return '/propose'
    return None

# 복합 자연어를 순서대로 실행할 작업 목록으로 만드는 함수(복합 문장 분리 > command_for() 검사 > 순서 리스트 반환)
# 명확한 복합 요청만 작업 목록으로 나누고 알 수 없는 문장과 업무 조건은 원문 그대로 보존한다.
def plan_actions(text: str, *, source_name=None, is_proposal_request=None, _depth=0) -> list[dict]:
    whole = [{'text': text, 'command': None}]
    if _depth>=8:
        return [{'text':text,'command':'@clarify'}]
    if source_name is not None:
        return whole
    if text.strip().startswith('/'):
        return [{'text': text, 'command': command_for(text, is_proposal_request=is_proposal_request)}]
    
    
    if len(text) > 12000:
        return whole
    
    
    
    leading=re.match(r'^(.+?[.!?。！？])\s+(.+)$',text,re.S)
    if leading:
        head,tail=leading.groups()
        command=command_for(head,is_proposal_request=is_proposal_request)
        if command in ('@resolve','/generate-document'):
            trailing=plan_actions(tail,is_proposal_request=is_proposal_request,_depth=_depth+1)
            if len(trailing)<8 and not any(a['command']=='@clarify' for a in trailing):
                task={'text':head,'command':command}
                return trailing+[task] if command=='/generate-document' and all(a['command'] is None for a in trailing) else [task]+trailing
            return [{'text':text,'command':'@clarify'}]
    split = re.compile(_SPLIT.pattern + r'|\r?\n+|(?<=[.!?。！？])\s+(?=(?:기획서|요구사항|질문|제안|모든 제안|전체 제안|미처리|미해결|원문)\b)')
    spans=[]; start=0
    for match in split.finditer(text):
        
        # 명령형 끝맺음을 확인해 이름이 고로 끝나는 일반 명사를 작업 경계로 오인하지 않게 한다.
        prefix=text[start:match.start()].rstrip(' ,')
        if prefix.endswith('고') and not re.search(
                r'(?:보여주고|알려주고|찾아주고|찾아보고|검토하고|확인하고|변경하고|수정하고|삭제하고|추가하고|승인하고|반려하고|보류하고|제안하고|만들고|생성하고|재시도하고|철회하고|유지하고|작성하고|다시 열고)$',prefix):
            continue
        if text[start:match.start()].strip(' ,.;\n\r'):
            spans.append((start,match.start()))
        start=match.end()
    if text[start:].strip(' ,.;\n\r'):
        spans.append((start,len(text)))
    endings = {'보여주고':'보여줘','알려주고':'알려줘','찾아주고':'찾아줘',
               '검토하고':'검토해줘','확인하고':'확인해줘','찾아보고':'찾아줘',
               '변경하고':'변경해줘','수정하고':'수정해줘','삭제하고':'삭제해줘',
               '검토한':'검토해줘','확인한':'확인해줘','보여준':'보여줘','알려준':'알려줘','승인하고':'승인해 줘',
               '반려하고':'반려해 줘','보류하고':'보류해 줘','제안하고':'제안해 줘',
               '제안한':'제안해 줘','만들고':'만들어 줘','생성하고':'생성해 줘',
               '재시도하고':'재시도해 줘','철회하고':'철회해 줘','다시 열고':'다시 열어 줘',
               '유지하고':'유지해 줘','작성하고':'작성해 줘'}
    chunks=[]
    for a,b in spans:
        chunk=text[a:b].strip(' ,.;\n\r')
        for ending,replacement in endings.items():
            if chunk.endswith(ending):
                chunk=chunk[:-len(ending)]+replacement;break
        chunks.append(chunk)
    if len(chunks)>1:
        groups=[shared_read_objects(c, command_for) or [{'text':c,'command':command_for(c,is_proposal_request=is_proposal_request)}] for c in chunks]
        mapped=[g[0]['command'] for g in groups]
        if not any(mapped):
            return whole
        if all(mapped):
            if sum(map(len,groups))>8:
                return [{'text':text,'command':'@clarify'}]
            return [a for g in groups for a in g]
        
        
        first=next(i for i,v in enumerate(mapped) if v)
        if first and all(mapped[first:]) and sum(map(len,groups[first:]))+1<=8:
            prefix=text[spans[0][0]:spans[first-1][1]].strip(' ,.;\n\r')
            explicit_change=bool(re.search(r'(?:변경|수정|삭제|추가|바꿔)(?:하고|한|해\s*줘|해\s*주세요|해줘|할게|해|줘)',prefix))
            if explicit_change:
                
                if first==1: prefix=chunks[0]
                return [{'text':prefix,'command':None}]+[a for g in groups[first:] for a in g]
        
        
        
        if mapped[0] and (natural_intent(chunks[0]) or query_spec(chunks[0]) or len(groups[0])>1):
            return [{'text':text,'command':'@clarify'}]
        return whole
    coordinated=shared_read_objects(text, command_for)
    if coordinated:return coordinated
    canonical=command_for(text,is_proposal_request=is_proposal_request)
    return [{'text':text,'command':canonical}]


# Python으로만 자연어 요청을 처리하기 어려울 때 LLM에게 판단을 맡기는 함수
# 짧은 조회·제안 요청에 한해 LLM 보조 분류를 사용하고 수정·승인 요청은 제외한다.
def classify_readonly_natural(text: str, processor) -> str | None:
    if not isinstance(text, str) or len(text) > 120 or '\n' in text or text.strip().startswith('/'):
        return None
    if not re.search(r'(?:질문|이력|제안|보완|부족|기획서\s*상태)', text):
        return None
    if not re.search(r'(?:보여|알려|찾아|검토|조회|확인|추천|제안해)', text):
        return None
    if re.search(r'(?:수정|삭제|변경|반영|적용|승인|철회|취소|바꿔)', text):
        return None
    model = getattr(processor, 'model', None)
    request = getattr(model, 'request', None)
    if not callable(request):
        return None
    from typing import Literal
    from pydantic import BaseModel
    # 사용자 요청의 작업 종류와 처리 범위를 담는다.
    class Intent(BaseModel):
        action: Literal['questions','question-history','suggestions','propose','document-status','none']
    response = request({'user_message': text},
        '사용자 요청이 조회/AI 보완 제안인지 분류한다. 새 기능 요구사항이나 불명확한 입력은 none. '
        '허용: questions, question-history, suggestions, document-status, propose, none. '
        '요구사항 수정/승인/삭제 의도는 절대 조회 또는 제안으로 바꾸지 않는다.', Intent)
    return None if response.action == 'none' else '/' + response.action
