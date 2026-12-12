# 조회 대상을 분류하고 저장된 기능·정책·데이터·기술 정보를 읽기 전용 응답으로 구성한다.

from __future__ import annotations
import re

# 조회 명령의 문법과 삭제 정책 같은 업무 명칭을 구분한다.
READ_END = re.compile(r'\s*(?:좀\s*)?(?:보여\s*(?:줘|주세요|줄래|주라)|알려\s*(?:줘|주세요|줄래|주라)|조회\s*해\s*(?:줘|주세요)|확인\s*해\s*(?:줘|주세요)|설명\s*해\s*(?:줘|주세요)|정리\s*해\s*(?:줘|주세요)|어떻게\s*(?:돼|되어\s*있어|정했어|정했지|돼\s*있지)|(?:뭐|무엇)(?:야|예요|인가요|였지|였어)|며칠(?:이야|인가요)|몇\s*개(?:야|인가요))\s*[.!?。！？]*$')

# 취소·삭제·승인이라는 명사만으로 요구사항 변경 요청이라고 판단하지 않는다.
CHANGE = re.compile(r'(?:추가|수정|변경|삭제|승인|반려|취소|철회|반영|적용|보류|재개|등록)(?:\s*(?:해\s*(?:줘|주세요|줄래)|하고|한\s*다음|하도록|할\s*수|할\s*때|해야|할게))|바꿔|없애|만들어|유지해|(?:사용자|직원|회원|고객|관리자|운영자|시스템)(?:은|는|이|가|에게|한테)\s*|(?:하면|하는\s*경우|했을\s*때|해야\s*해|수\s*있어야)|(?:성공|실패|클릭|선택|로그인|입력|신청|등록|접속|제출|취소)\s*(?:시\b|후\b|했을\s*때)|(?:화면|페이지|팝업|목록)\s*(?:에|에서)\s*')
_PREFIX = re.compile(r'^(?:(?:지금까지|현재|지금|기존|이전에|확정된|정리된|정리한|최신|우리\s*프로젝트의|이번\s*프로젝트의|이번\s*기획서의)\s*)+')
_TRAIL = re.compile(r'(?:\s*(?:모두|전체|전부|만|좀|다시|자세히|간단히|을|를|은|는|이|가|도|의))+$')

_TARGET_READ_END = re.compile(r'\s*(?:좀\s*)?(?:말해\s*(?:줘|주세요|줄래|주라)|'
                              r'궁금해(?:요)?|알고\s*싶어(?:요)?|확인하고\s*싶어(?:요)?)\s*[.!?。！？]*$')
_FOLLOW_UP_READ = re.compile(r'(?:언제|어디|누가|무엇|뭐|어떤|얼마|몇\s*(?:일|주|개월|개)|어떻게).*'
                             r'(?:했지|됐지|였지|잡혔어|정했어|인가요|이야|야)\s*[?!？]*$')
_MIXED_READ = re.compile(r'[,;/\n]|[.!?。！？]\s*\S|(?:그리고|그다음|후에)\s|'
                         r'(?:보여주|알려주|말해주|바꾸|지우|넣|빼|덧붙이)고\s')
_COORDINATED_READ = re.compile(r'(?:과|와|이랑|랑|및)\s+')


# 독립 조회에서 대상 이름을 분리하고, 의역 조회에는 빈 문자열을 반환한다.
def target_read_body(text):
    raw = text.strip()
    if (not raw or len(raw) > 350 or raw.startswith('/') or re.match(r'^Q\d{4,}', raw, re.I)
            or CHANGE.search(raw) or _MIXED_READ.search(raw)):
        return None
    end = READ_END.search(raw) or _TARGET_READ_END.search(raw)
    if end and raw[:end.start()].strip():
        return raw[:end.start()].strip()
    if _FOLLOW_UP_READ.search(raw):
        return ''
    return None


# 문장 끝이 조회를 요청하는 표현인지 확인한다.
def has_read_suffix(text):
    return bool(READ_END.search(text.strip()) or _TARGET_READ_END.search(text.strip()))


# 복합 조회를 제외하고 단일 조회의 대상을 분리한다.
def standalone_lookup_body(text):
    body = target_read_body(text)
    return None if body and _COORDINATED_READ.search(body) else body


# 명확한 컬렉션 조회만 기존 저장값으로 직접 처리한다. 복합 작업, 의역,
# 임의 필드 조합과 미해결 입력은 기존 의미 분석 경로에 남긴다.
_COLLECTION_PREFIX = re.compile(r'^(?:(?:현재|지금|기존|확정된|정의된|정리된)\s+)*')
_COLLECTION_ALL = r'(?:각|모든|전체)\s*'
_COLLECTION_QUANTIFIER = r'(?:\s*(?:모두|전부|전체))?'
_COLLECTION_OBJECT = r'(?:을|를)?' + _COLLECTION_QUANTIFIER
_DATA_FIELD_NAMES = {
    '이름': 'name', '항목명': 'name', '명칭': 'name',
    '출처': 'source', '정보 출처': 'source',
    '형식': 'format',
    '필수 여부': 'required', '필수성': 'required',
}


# 명확한 목록 조회 요청을 기존 조회 대상으로 연결한다.
def _direct_collection_spec(state, text):
    if (not state.cells or state.questions or state.source_review_status != 'verified'
            or state.initial_analysis_status in ('pending', 'failed')
            or (state.initial_input_status == 'accepted' and state.initial_analysis_status != 'completed')
            or state.pending_declarations or state.pending_answer_notes or state.assessment_pending
            or any(item.status == 'pending' for item in state.input_requests)):
        return None
    raw = text.strip()
    if (not raw or len(raw) > 160 or raw.startswith('/') or CHANGE.search(raw)
            or re.search(r'[\n\r;/]|[.!?。！？]\s*\S', raw)):
        return None
    end = READ_END.search(raw)
    if not end:
        return None
    body = _COLLECTION_PREFIX.sub('', raw[:end.start()].strip()).strip()
    # 이미 검증된 단일 저장 항목 조회는 기존 분류/렌더러를 직접 이용한다.
    # 임의 주어, 복합 조회, 평가/제안 및 질문 답변은 기존 경로에 남긴다.
    if standalone_lookup_body(raw) is not None:
        spec = query_spec(raw)
        if spec and spec['kind'] in {'retention','data','features','exceptions','permissions'} and not spec.get('subject'):
            if any(kind == spec['kind'] and re.fullmatch(pattern, _noun(body)) for pattern,kind in FIELDS):
                return spec
    # 출시 포함 여부는 저장된 bool만 따른다. 미정/제외는 포함하지 않는다.
    if re.fullmatch(r'(?:출시\s*범위\s*에\s*포함된|출시\s*대상인)\s*(?:모든\s*|전체\s*)?(?:주요\s*)?기능' + _COLLECTION_OBJECT, body):
        return {'kind': 'features', 'included_only': True}
    if re.fullmatch(_COLLECTION_ALL + r'(?:주요\s*)?기능(?:의)?\s*(?:완료\s*(?:조건|기준)|인수\s*조건)(?:을|를)?(?:\s*(?:기능별로|기능별|각각))?' + _COLLECTION_QUANTIFIER, body):
        return {'kind': 'criteria'}
    # 쉼표를 허용하는 유일한 새 경로: 전체 데이터의 명시적 표준 필드 묶음.
    # 다른 조회 대상, 변경 지시, 추가 설명, 중복/미지 필드는 일치하지 않는다.
    match = re.fullmatch(_COLLECTION_ALL + r'데이터\s*(?:항목|필드)(?:의)?\s+(.+?)' + _COLLECTION_OBJECT, body)
    if match:
        fields = re.sub(r'형식\s*(?:및|과)\s*구조', '형식', match.group(1))
        labels = re.split(r'\s*,\s*|(?:와|과|이랑|랑)\s+|\s+(?:및|그리고)\s+', fields)
        keys = [_DATA_FIELD_NAMES.get(re.sub(r'\s+', ' ', label.strip())) for label in labels]
        if len(keys) == 4 and set(keys) == {'name', 'source', 'format', 'required'}:
            return {'kind': 'target', 'ref': 'data_rules.fields'}
    return None


# 현재 요구사항에 직접 매칭되는 조회 범위를 확인한다.
def stored_read_spec(template, state, text):
    from core.read_targets import matching_targets, read_targets

    body = target_read_body(text)
    if body and not state.questions:
        if re.fullmatch(r'(?:전체|모든)\s*데이터\s*(?:항목|필드)(?:을|를)?', body):
            return {'kind': 'data'}
        match = re.fullmatch(r'(FEAT-\d+)과?\s*관련된\s*예외\s*처리', body, re.I)
        if match:
            return {'kind': 'exceptions', 'subject': match.group(1).upper()}
    direct = _direct_collection_spec(state, text)
    if direct is not None:
        return direct
    if standalone_lookup_body(text) is not None and query_spec(text)=={'kind':'undecided'}:
        return {'kind':'undecided'}
    # 명시적 답변과 문맥상 답변은 기존 질문 처리 경로에서 다룬다.
    if not state.cells:
        return None
    if not state.questions and _conditional_read_spec(text):
        return {'kind':'data','required_filter':'conditional'}
    if state.questions:
        body=standalone_lookup_body(text)
        if body and re.match(r'^(?:(?:현재|지금|확정된)\s+)*(?:각|모든|전체)\s+',body):
            matches=matching_targets(read_targets(template.export(state)),body)
            if len(matches)==1 and matches[0].is_projection:
                return {'kind':'target','ref':matches[0].ref}
        return None
    body = target_read_body(text)
    if not body:
        return None
    targets = read_targets(template.export(state))
    matches = matching_targets(targets, body)
    if not matches:
        if standalone_lookup_body(text) is not None and re.search(r'기술\s*스택|사용\s*기술|확정\s*기술|기술\s*목록', body):
            legacy = query_spec(text)
            if legacy and legacy['kind'] == 'technology' and legacy.get('subject'):
                # 실제 저장된 기술 영역만 연결한다. 다른 문맥의 기술 언급은 제외한다.
                from core.planning_schema import identity
                subject = identity(legacy['subject']).casefold().replace('·', '').replace('ㆍ', '')
                rows = [target for target in targets.values()
                        if target.path == 'release_scope.tech_stack' and isinstance(target.value, dict)
                        and identity(target.value.get('area', '')).casefold().replace('·', '').replace('ㆍ', '') == subject]
                if len(rows) == 1:
                    return {'kind': 'target', 'ref': rows[0].ref}
                if len(rows) > 1:
                    return {'kind': 'ambiguous_target', 'candidates': [row.ref for row in rows]}
        excluded_spec = query_spec(text) if standalone_lookup_body(text) is not None else None
        if excluded_spec and excluded_spec['kind'] in ('feature', 'features') and excluded_spec.get('subject'):
            from core.planning_schema import identity
            subject = identity(excluded_spec['subject']).casefold()
            if any(identity(value).casefold() in (subject, subject + '기능')
                   for value in template.export(state)['release_scope']['out_of_scope']):
                return excluded_spec
        feature_id = re.match(r'^(FEAT-\d+)(?=\s|을|를|$)', body, re.I)
        if feature_id and not matching_targets(targets, feature_id[1]):
            return {'kind': 'target', 'ref': None}
        return None
    legacy = query_spec(text)
    if legacy and legacy['kind'] != 'unknown' and not legacy.get('subject'):
        # 기존 조회 분류는 이전 처리 경로를 사용한다.
        return None
    if len(matches) > 1:
        return {'kind': 'ambiguous_target', 'candidates': [target.ref for target in matches]}
    target = matches[0]
    if legacy and legacy['kind'] == 'criteria' and target.path == 'release_scope.features.done_criteria':
        return legacy
    return {'kind': 'target', 'ref': target.ref}


FIELDS = (
    (r'완료\s*(?:조건|기준)|인수\s*조건', 'criteria'),
    (r'(?:보관\s*(?:및|과|와|·|/)?\s*삭제|저장\s*(?:및|과|와|·|/)?\s*관리|보관|삭제|저장)\s*(?:정책|규칙|기간|방식)', 'retention'),
    (r'(?:데이터\s*(?:항목|필드|요소|구조)|입력\s*데이터|출력\s*데이터)', 'data'),
    (r'(?:화면\s*(?:구성|목록|정보|설계)|사용자\s*흐름)', 'screens'),
    (r'(?:기술\s*스택|사용\s*기술|확정\s*기술|기술\s*목록)', 'technology'),
    (r'(?:(?:이용|접근)\s*)?권한\s*(?:정책|규칙|조건)?', 'permissions'),
    (r'(?:예외\s*(?:처리|상황|조건|규칙)?|오류\s*처리)', 'exceptions'),
    (r'(?:입력\s*검증|검증\s*규칙)', 'validation'),
    (r'(?:무결성\s*(?:정책|규칙)?|동시성\s*정책)', 'integrity'),
    (r'(?:동작\s*(?:정책|규칙)|상태\s*변화)', 'behavior'),
    (r'(?:출시\s*제외|제외\s*(?:기능|범위))', 'excluded'),
    (r'(?:출시\s*범위|기능\s*목록|주요\s*기능)', 'features'),
    (r'(?:제공\s*환경|지원\s*플랫폼)', 'platforms'),
    (r'(?:프로젝트\s*목표|기획\s*목표|성공\s*지표)', 'goals'),
    (r'(?:수정된|변경된|최신|기존)?\s*정책(?:\s*목록)?', 'policies'),
    (r'(?:요구사항\s*요약|요약\s*요구사항)', 'summary'),
    (r'(?:요구사항\s*전체|전체\s*요구사항|요구사항\s*상세)', 'all'),
)


# 조회 표현의 조사와 공백을 정리해 대상 이름을 비교한다.
def _noun(text):
    return _TRAIL.sub('', _PREFIX.sub('', text.strip())).strip()


# 조건부 필수 컬렉션의 명시적 필터만 인식한다. 일반 요청을 재분석하지 않는다.
def _conditional_noun(noun):
    return bool(re.fullmatch(r'(?:모든\s*|전체\s*)?조건부\s*필수(?:인)?\s*(?:데이터\s*)?(?:항목|필드|데이터)(?:\s*(?:과|와|및)\s*(?:각각의?\s*|각\s*항목의?\s*)?(?:필수\s*)?조건)?', noun) or re.fullmatch(r'데이터\s*(?:항목|필드)\s*중\s*조건부\s*필수(?:인\s*(?:항목|필드))?', noun))


# 조건부 필수 또는 선택 항목의 조회 범위를 찾는다.
def _conditional_read_spec(text, *, allow_fragment=False):
    body = target_read_body(text)
    if body and READ_END.search(text.strip()):
        return _conditional_noun(_noun(body))
    if allow_fragment and body is None and target_read_body(text.rstrip() + ' 알려줘'):
        return _conditional_noun(_noun(text.strip()))
    return False


# 명확한 읽기 요청에서 조회 종류와 대상만 추출한다.
def query_spec(text: str):
    raw = text.strip()
    if not raw or raw.startswith('/') or re.match(r'^Q\d{4,}\s*[:：]',raw,re.I) or len(raw)>350 or '\n' in raw or CHANGE.search(raw):
        return None
    if re.fullmatch(r'(?:현재\s*|지금까지\s*)?요구사항(?:을|를)?\s*요약\s*해\s*(?:줘|주세요|줄래)[.!?。！？]*',raw):
        return {'kind':'summary'}
    end=READ_END.search(raw)
    if not end:return None
    
    
    if re.search(r'(?:보여주고|알려주고|조회하고|확인하고)\s+',raw[:end.start()]):
        return None
    noun=_noun(raw[:end.start()])
    # 하나의 데이터 컬렉션에 대한 필터와 조건 요청이지 두 개의 독립 조회가 아니다.
    if _conditional_noun(noun):
        return {'kind':'data','required_filter':'conditional'}
    if re.fullmatch(r'(?:아직\s*)?(?:미정(?:인)?|미확정(?:인)?|확정되지\s*않은|결정되지\s*않은|결정하지\s*않은)\s*(?:사항|항목|내용|부분)', noun):
        return {'kind':'undecided'}
    if re.search(r'(?:미정|미확정|결정되지\s*않은|확정되지\s*않은|아직\s*결정하지\s*않은)', noun) and re.search(
            r'(?:필수\s*(?:사항|정보|요구사항|항목)|요구사항|결정|미정\s*사항)', noun):
        return {'kind':'undecided'}
    # 집합의 각 행에 대한 기준은 기존 전체 기능 기준 조회로 표현한다.
    if re.fullmatch(r'(?:각|모든|전체)\s*(?:주요\s*)?기능(?:의)?\s*완료\s*(?:조건|기준)', noun):
        return {'kind':'criteria'}
    whole=re.fullmatch(r'(?:전체|모든|프로젝트\s*전체)(?:의)?\s+(.+)',noun)
    if whole:
        for pattern,kind in FIELDS:
            if re.fullmatch(pattern,whole.group(1)):
                return {'kind':kind}
    
    qualified=re.fullmatch(r'(?:수정된|변경된)\s+(.+)',noun)
    if qualified and any(re.fullmatch(pattern,qualified.group(1)) for pattern,_ in FIELDS):
        noun=qualified.group(1)
    if not noun:return None
    if re.fullmatch(r'(?:(?:이전|이전에|예전에)\s*)?보류(?:한|된)?\s*질문(?:\s*(?:목록|이력))?',noun):
        return {'kind':'deferred'}
    if re.fullmatch(r'요구사항(?:\s*목록)?',noun):return {'kind':'all'}
    for pattern,kind in FIELDS:
        if re.fullmatch(pattern,noun):return {'kind':kind}
    for pattern,kind in FIELDS:
        match=re.fullmatch(r'(.{1,100}?)\s*(?:기능(?:의)?\s*|의\s*|관련\s*|\s+)('+pattern+r')',noun)
        if match:
            subject=match.group(1).strip()
            
            return {'kind':kind,'subject':subject}
    match=re.fullmatch(r'(.{1,100}?)\s*기능(?:의?\s*(?:내용|정보|설명|동작))?',noun)
    if match:return {'kind':'feature','subject':match.group(1).strip()}
    if re.fullmatch(r'(?:그거|그\s*내용|해당\s*내용|이\s*내용|저장된\s*내용)',noun):return {'kind':'unknown'}
    
    if re.search(r'요구사항|기획서|확정\s*데이터|프로젝트\s*(?:정보|정책)|(?:기능|데이터)\s*(?:의\s*)?(?:정보|항목|조건|기준|목록|정책)',noun) and not re.search(r'부족|보완|제안|추천|상태|질문',noun):
        return {'kind':'unknown'}
    return None


# 조회 설명을 실제 읽기 명령으로 변환한다.
def query_command(text):
    spec=query_spec(text)
    if not spec:return None
    if spec['kind']=='deferred':return '/question-history'
    if spec['kind']=='all':return '/state'
    return '@read'


# 나열된 모든 대상이 조회 항목인 경우에만 복수 조회로 확장한다.
def shared_read_objects(chunk, classify):
    text=chunk.strip().rstrip('.!?。！？')
    end=READ_END.search(text)
    if not end or CHANGE.search(text):return []
    body=text[:end.start()].strip();verb=end.group().strip()
    parts=re.split(r'\s*(?:와|과)\s+(?=\S)|\s+(?:및|그리고)\s+|,\s*',body)
    if len(parts)<2 or len(parts)>8:return []
    spec=query_spec(chunk)
    if spec and spec.get('required_filter') == 'conditional':return []
    if spec and spec['kind']=='retention' and re.search(r'보관\s*(?:및|과|와|·|/)\s*삭제|저장\s*(?:및|과|와|·|/)\s*관리',body):return []
    results=[];unresolved=False;shared_subject=None
    for part in parts:
        part=part.strip()
        
        if re.fullmatch(r'요구사항\s*정리(?:가|는)?\s*(?:다\s*)?(?:완료됐는지|완료되었는지|끝났는지)(?:도)?',part):
            phrase='요구사항 정리가 완료됐어?'
        else:phrase=part+' '+verb
        part_spec=query_spec(phrase)
        if part_spec and part_spec.get('subject'):
            shared_subject=part_spec['subject']
        elif (shared_subject and part_spec and part_spec['kind'] in
              {'criteria','exceptions','data','screens','permissions','behavior'}
              and not re.match(r'^(?:전체|모든|프로젝트\s*전체)',part)):
            phrase=shared_subject+' 기능의 '+phrase
        cmd=classify(phrase)
        if not cmd or cmd in ('/propose','@resolve','@clarify') or cmd.startswith(('/approve','/reject','/generate','/defer','/resume','/withdraw','/retry')):
            unresolved=True
            continue
        results.append({'text':phrase,'command':cmd})
    if unresolved:
        # 보관 및 삭제 정책처럼 하나로 정의된 정책은 억지로 복수 조회로 나누지 않는다.
        
        if query_spec(chunk) and query_spec(chunk)['kind']!='unknown':return []
        if results:return [{'text':chunk,'command':'@clarify'}]
        return []
    return results



# 지정한 명령이 요구사항을 바꾸지 않는 조회인지 확인한다.
def read_only_command(command):
    return bool(command and command.split(' ',1)[0] in {
        '@read','/state','/questions','/question-history','/suggestions',
        '/pending-inputs','/sources','/source','/handoff','/document-status'})


from questions.question_display import deferred_message


# 저장된 값만 조회하고 검증 미완료 값은 초안임을 표시한다.
def read_message(template,state,text,*,spec=None):
    from core.user_response import requirements_message, section_lines, format_feature
    from core.data_requirement_read import conditional_statements
    spec = query_spec(text) if spec is None else spec
    if spec is None or spec['kind']=='unknown':
        return ('어떤 내용을 조회할지 확인하지 못했어요. 기능명, 완료 기준, 데이터 항목, 정책 등 조회할 대상을 알려 주세요. 기존 요구사항은 변경하지 않았어요.','blocked')
    kind=spec['kind'];subject=spec.get('subject');doc=template.export(state);scope=doc['release_scope']
    input_validation=doc['data_rules']['input_validation']
    # 검토된 조회 종류를 유지한다. 컬렉션의 명시적 필터만 좁게 복원한다.
    if ((kind == 'data' and not subject) or
            (kind == 'target' and spec.get('ref') == 'data_rules.fields')):
        if _conditional_read_spec(text, allow_fragment=True):
            spec={'kind':'data','required_filter':'conditional'};kind='data';subject=None
    if kind=='deferred':return deferred_message(state),'success'
    if kind=='undecided':return undecided_message(template,state),'success'
    if kind=='all':return requirements_message(template,state),'success'
    if not state.cells:return '저장된 요구사항이 없어요.','success'
    if kind=='summary':
        ov=doc['overview'];lines=['요구사항 요약',ov['project_name'],ov['summary'],doc['goals']['expected_change'], '주요 기능: '+', '.join(f['name'] for f in scope['features'] if f['name'])]
        body='\n'.join(dict.fromkeys(v for v in lines if v))
    elif kind in ('target', 'ambiguous_target'):
        from core.read_targets import read_targets
        targets = read_targets(doc)
        if kind == 'ambiguous_target':
            titles = [targets[ref].title for ref in spec['candidates'] if ref in targets]
            return ('어느 항목을 조회할까요? ' + ', '.join(titles[:6]) +
                    ' 중에서 항목 이름과 섹션 또는 ID를 함께 알려 주세요.', 'blocked')
        target = targets.get(spec.get('ref'))
        if target is None:
            return '현재 요구사항에서 조회 대상을 찾을 수 없어요. 항목 이름이나 ID를 다시 알려 주세요.', 'blocked'
        names = {f['id']: f['name'] for f in scope['features']}
        if target.is_projection:
            lines=[target.title]
            for name, value in target.value:
                rendered=section_lines(name, value, names=names) if value not in (None, '', []) else []
                lines.extend('  '+line for line in (rendered or [name+': 아직 정해지지 않았어요.']))
        else:
            lines = format_feature(target.value) if target.is_feature else section_lines(target.title, target.value, names=names, input_validation=input_validation)
        body = '\n'.join(lines) or target.title + ' 값은 아직 정해지지 않았어요.'
    else:
        features=scope['features'];names={f['id']:f['name'] for f in features}
        # 공백과 대소문자를 정리해 이름 비교에 사용할 값을 만든다.
        def norm(v):return re.sub(r'\s+','',str(v or '')).casefold()
        selected=[f for f in features if subject is None or norm(subject) in (norm(f['name']),norm(f['id']))]
        if kind == 'features' and spec.get('included_only') is True:
            selected = [f for f in selected if f['included_in_release'] is True]
        data_rows=[d for d in doc['data_rules']['fields'] if subject is not None and norm(d['name'])==norm(subject)]
        feature_kinds={'feature','criteria','features','permissions','exceptions','behavior','data','screens'}
        if subject and kind in ('feature', 'features') and not selected:
            excluded = [value for value in scope['out_of_scope'] if norm(value) in (norm(subject), norm(subject + ' 기능'))]
            if excluded:
                return '출시 제외 항목이에요: ' + ', '.join(excluded) + '.', 'success'
        if subject and kind in feature_kinds and not selected and not (kind=='data' and data_rows):
            return ('요청한 기능 또는 데이터 항목을 찾지 못했어요: '+subject+'. 정확한 이름을 알려 주세요.','blocked')
        if subject and len(selected)>1:
            return '동일한 이름의 기능이 여러 개 있어요. 조회할 기능을 구체적으로 지정해 주세요.','blocked'
        if subject and kind not in feature_kinds and kind!='retention':
            return '해당 항목을 특정 범위로 조회할 수 없어요. 조회할 항목을 다시 지정해 주세요.','blocked'
        ids={f['id'] for f in selected}
        if kind in ('feature','features','criteria'):
            lines=[]
            for f in selected:
                if kind=='criteria':lines.extend([f"{f['name']} 완료 기준",*['  - '+c for c in f['done_criteria'] or ['아직 확정된 완료 기준이 없어요.']]])
                else:lines.extend(format_feature(f))
            body='\n'.join(lines) or ('출시 포함으로 확정된 기능이 없어요.' if kind == 'features' and spec.get('included_only') is True else '저장된 기능이 없어요.')
        elif kind=='retention':
            policy=doc['data_rules']['storage_and_management']
            if subject and not data_rows and not selected and (not policy or norm(subject) not in norm(policy)):
                return '해당 보관·삭제 정책의 대상을 찾지 못했어요: '+subject+'.','blocked'
            
            body='보관 및 삭제 정책'+(' (프로젝트 전체)' if subject else '')+'\n'+(policy or '확정된 보관 정책이 없어요.')
        elif kind=='data':
            rows=data_rows or [d for d in doc['data_rules']['fields'] if not subject or ids.intersection(d['related_features'])]
            if spec.get('required_filter') == 'conditional':
                lines=['조건부 필수 데이터 항목']
                for row in rows:
                    conditions=[condition for required, condition in conditional_statements(row, input_validation) if required=='필수']
                    if conditions:
                        lines.append(f"{row['name']}: " + '; '.join(conditions))
                body='\n'.join(lines) if len(lines)>1 else '저장된 데이터 항목에서 명시적인 조건부 필수 조건을 확인하지 못했어요.'
            else:
                body='\n'.join(section_lines('데이터 항목',rows,names=names,input_validation=input_validation)) or '해당 데이터 항목이 없어요.'
        elif kind=='screens':
            rows=[d for d in doc['user_experience']['screens'] if not subject or ids.intersection(d['related_features'])]
            body='\n'.join(section_lines('화면 구성',rows,names=names)) or '해당 화면 정보가 없어요.'
            if not subject and doc['user_experience']['flow']:body+='\n사용 흐름: '+doc['user_experience']['flow']
        elif kind=='exceptions':
            rows=[d for d in doc['policies']['exceptions'] if not subject or ids.intersection(d['related_features'])]
            body='\n'.join(section_lines('예외 처리',rows,names=names)) or '해당 예외 처리 정보가 없어요.'
        elif kind=='policies':
            body='\n'.join(section_lines('정책',doc['policies'],names=names)+section_lines('데이터 처리 정책',{k:v for k,v in doc['data_rules'].items() if k!='fields'},names=names)) or '확정된 정책이 없어요.'
        else:
            values={'technology':('확정 기술',scope['tech_stack']), 'permissions':('이용 권한',doc['policies']['eligibility_and_permissions']), 'behavior':('동작 정책',doc['policies']['behavior_and_state_changes']), 'validation':('입력 검증',doc['data_rules']['input_validation']), 'integrity':('무결성 정책',doc['data_rules']['error_and_integrity_handling']), 'excluded':('출시 제외',scope['out_of_scope']), 'platforms':('제공 환경',scope['supported_platforms']), 'goals':('목표 및 성공 지표',doc['goals'])}
            title,value=values[kind]
            if subject and kind in ('permissions','behavior'):
                
                
                title+=' (프로젝트 전체)'
                body='\n'.join(section_lines(title,value,names=names)) or '확정된 정책이 없어요.'
                
                
                feature=selected[0]
                body+='\n'+feature['name']+' 동작: '+(feature['behavior_and_value'] or '확정된 동작이 없어요.')
            else:body='\n'.join(section_lines(title,value,names=names)) or title+' 정보가 없어요.'
    if state.source_review_status!='verified':body='현재 저장된 초안 (원문 검증 미완료)\n'+body
    return body,'success'


# 저장된 결정 상태와 검토되지 않은 후보를 구분하여 읽기 전용으로 표시한다.
def undecided_message(template,state):
    from core.user_response import blocker_details, question_rows
    from proposals.proposal_flow import pending_batch, active_items

    doc=template.export(state)
    lines=['현재 기록된 미확정 사항']
    rows=question_rows(state)
    lines.append('활성 질문: '+(', '.join(f"{q['question_id']} {q['text']}" for q in rows) if rows else '없음'))
    lines.append('보류 질문: '+(', '.join(f'{q.id} {q.text}' for q in state.deferred_questions) if state.deferred_questions else '없음'))
    required=[b['reason'] for b in blocker_details(template,state)
              if b['code'] in {'missing_requirements','questions','deferred_decision','assessment_pending'}]
    lines.append('필수 결정·검토 상태: '+('; '.join(required) if required else '현재 검토 기록에 차단 항목 없음'))
    batch=pending_batch(state)
    proposals=active_items(batch) if batch is not None else []
    lines.append('미승인 제안: '+(', '.join(f'{batch.id} {item_id}' for item_id,_,_ in proposals) if proposals else '없음'))
    pending=[r.id for r in state.input_requests if r.status=='pending']
    lines.append('미처리 입력: '+(', '.join(pending) if pending else '없음'))
    # 추가 고려 사항은 필수 질문과 별개로 저장된다. 확정된 blocker로 승격하지 않는다.
    considerations=[item for item in doc['policies'].get('open_considerations', []) if isinstance(item,str) and item.strip()]
    if considerations:
        lines.extend(['저장된 추가 고려 사항(미정 포함):', *['  - '+item for item in considerations]])
    # required=True는 데이터의 필수 여부이며 출처 미정만으로 P0 질문이라고 단정할 수 없다.
    candidates=[row['name'] for row in doc['data_rules']['fields']
                if row.get('required') is True and not row.get('source') and row.get('name')]
    if candidates:
        lines.append('추가 검토 후보(필수 데이터의 출처 미정, 필수 질문 여부 미판정): '+', '.join(candidates))
    lines.append('위 목록은 저장된 검토 결과입니다. 원문 의미의 누락 여부는 이 조회만으로 새로 판정하지 않았어요.')
    return '\n'.join(lines)
