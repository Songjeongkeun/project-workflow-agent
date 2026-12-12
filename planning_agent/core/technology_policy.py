# 확정 요구사항과 기술 선택·결정 유보를 바탕으로 필요한 기술 영역과 누락을 계산한다.

from __future__ import annotations

import re


ROLE_LABELS = {
    'frontend': '사용자 UI·프론트엔드', 'backend': '백엔드·서버',
    'database': '지속 데이터 저장소', 'authentication': '인증·인가',
    'ai_ml': 'AI·ML', 'integration': '외부 시스템 연동',
    'runtime': '실행 언어·런타임', 'game_engine': '게임 엔진·프레임워크',
    'data_processing': '데이터 처리·분석', 'robotics': '로봇 제어',
    'embedded': '임베디드 실행 환경', 'implementation': '핵심 구현 기술',
    'styling': 'UI·스타일링 라이브러리', 'orm': 'ORM', 'build': '빌드 도구',
    'cache': '캐시', 'async_jobs': '비동기 작업·스케줄러', 'deployment': '배포·인프라',
    'ci_cd': 'CI/CD', 'testing': '테스트', 'migration': 'DB 마이그레이션',
    'design': '디자인 도구', 'other': '기타 기술',
}
CORE_ROLES = frozenset(('frontend','backend','database','authentication','ai_ml','integration',
                        'runtime','game_engine','data_processing','robotics','embedded','implementation'))




AREA_PATTERNS = {
    'migration': r'마이그레이션|migration',
    'ci_cd': r'ci\s*/\s*cd|ci[- ]?cd|지속적\s*(?:통합|배포)|파이프라인',
    'testing': r'테스트|test(?:ing)?|\be2e\b|품질\s*검증',
    'styling': r'스타일|styling|css\s*(?:프레임워크|라이브러리)|ui\s*(?:라이브러리|컴포넌트|프레임워크)|디자인\s*라이브러리',
    'orm': r'\borm\b|객체\s*관계\s*매핑',
    'cache': r'캐시|\bcach(?:e|ing)\b',
    'async_jobs': r'비동기|스케줄러|스케줄링|작업\s*큐|메시지\s*(?:큐|브로커)|async|scheduler|task\s*queue|broker',
    'deployment': r'배포|인프라|컨테이너|호스팅|클라우드|deployment|infrastructure|container|hosting|devops',
    'build': r'빌드|번들러|bundler|build\s*tool',
    'design': r'디자인\s*(?:도구|설계)|design\s*tool|프로토타이핑',
    'frontend': r'프론트\s*엔드|프런트\s*엔드|front[- ]?end|클라이언트\s*(?:ui|화면)|사용자\s*(?:ui|인터페이스)|\bui\b|\bgui\b|웹\s*화면|모바일\s*앱\s*개발|앱\s*프레임워크',
    'backend': r'백\s*엔드|back[- ]?end|서버\s*(?:개발|프레임워크|측|api)|\bserver\b|rest\s*api|api\s*(?:서버|프레임워크)',
    'database': r'데이터\s*베이스|\bdb\b|database|데이터\s*저장소|스토리지|\bstorage\b|영속\s*저장',
    'authentication': r'인증|인가|로그인\s*(?:기술|방식|라이브러리)|authentication|authorization|\bauth\b|\bsso\b',
    'ai_ml': r'인공지능|머신\s*러닝|딥\s*러닝|\bai\b|\bml\b|\bllm\b|agent\s*framework|에이전트\s*프레임워크',
    'integration': r'외부\s*(?:시스템|서비스|api)\s*(?:연동)?|시스템\s*연동|integration|결제\s*(?:api|연동)|메일\s*연동',
    'runtime': r'프로그래밍\s*언어|실행\s*언어|런타임|runtime|개발\s*언어|programming\s*language',
    'game_engine': r'게임\s*(?:엔진|프레임워크)|game\s*engine',
    'data_processing': r'데이터\s*(?:처리|분석)|data\s*(?:processing|analysis)|통계\s*분석',
    'robotics': r'로봇\s*(?:제어|프레임워크)|robotics',
    'embedded': r'임베디드|펌웨어|embedded|firmware',
    'implementation': r'핵심\s*구현\s*기술|도메인\s*특화\s*기술|core\s*implementation',
}
AUX_ROLES = frozenset(ROLE_LABELS) - CORE_ROLES - {'other'}
CHOICE_PATTERNS = {
    'migration': r'\balembic\b|\bflyway\b|\bliquibase\b',
    'ci_cd': r'gitlab\s*ci(?:/cd)?|github\s*actions|\bjenkins\b|circleci|azure\s*pipelines',
    'testing': r'\bpytest\b|\bplaywright\b|\bcypress\b|\bjest\b|\bvitest\b|\bjunit\b|\bselenium\b',
    'styling': r'tailwind|bootstrap|material\s*ui|\bmui\b|shadcn|chakra\s*ui|styled.components',
    'orm': r'sqlalchemy|\bprisma\b|\bhibernate\b|\btypeorm\b|\bsequelize\b',
    'cache': r'\bredis\b|\bmemcached\b',
    'async_jobs': r'\bcelery\b|\brabbitmq\b|\bkafka\b|\bsidekiq\b|\bbullmq\b|\bcron\b',
    'deployment': r'\bdocker\b|\bkubernetes\b|\bk8s\b|\bterraform\b|\baws\b|\bazure\b|\bgcp\b|\bnginx\b|\bvercel\b',
    'build': r'\bvite\b|\bwebpack\b|\brollup\b|\besbuild\b|\bmaven\b|\bgradle\b',
    'design': r'\bfigma\b|\bsketch\b|adobe\s*xd',
    'frontend': r'\breact(?:\s*native)?\b|\bvue(?:\.js)?\b|\bangular\b|\bsvelte(?:kit)?\b|\bnext(?:\.js|js)\b|\bnuxt(?:\.js|js)?\b|\bhtml(?:5)?\b|\bflutter\b|\bswiftui\b|jetpack\s*compose|\btkinter\b|\bpyqt\w*\b|\bqt\b|\belectron\b|\bstreamlit\b|\bgradio\b|\bwinforms\b|\bwpf\b',
    'backend': r'\bfastapi\b|\bdjango\b|\bflask\b|spring\s*boot|\bexpress(?:\.js)?\b|\bnestjs\b|\blaravel\b|ruby\s*on\s*rails|\basp\.net\b|\bkoa\b|\bgin\b|\bhono\b|\bactix\b',
    'database': r'postgres(?:ql)?|\bmysql\b|\bmariadb\b|\bsqlite\b|\bmongodb\b|\bdynamodb\b|\bfirestore\b|\bindexeddb\b|local\s*storage|\blocalstorage\b|\bduckdb\b|\bsql\s*server\b|\bneo4j\b|\bjson\s*(?:파일|file)|\bcsv\s*(?:파일|file)|파일\s*저장소|파일\s*기반\s*저장',
    'authentication': r'\bjwt\b|\boauth(?:\s*2(?:\.0)?)?\b|\boidc\b|\bsaml\b|\bopenid\b|서버\s*(?:관리\s*)?세션|세션\s*(?:인증|기반|쿠키)|(?<![A-Za-z0-9_])rbac(?![A-Za-z0-9_])|역할\s*기반\s*접근\s*제어|role[- ]based\s+access\s+control|(?:session|cookie)[ -]based|\bkeycloak\b|\bauth0\b|firebase\s*auth|supabase\s*auth',
    'ai_ml': r'\blanggraph\b|\blangchain\b|\bpytorch\b|\btensorflow\b|\bkeras\b|\bopenai\b|\banthropic\b|\bclaude\b|\bgpt[- ]?\w*\b|\bgemini\b|scikit[- ]learn|\bxgboost\b|\btransformers\b|\bollama\b',
    'integration': r'\bsmtp\b|\bstripe\b|\bpaypal\b|토스페이먼츠|\bwebhook\b|\bgrpc\b|\bmqtt\b',
    'runtime': r'\bpython\b|\bnode(?:\.js|js)\b|\bjavascript\b|\btypescript\b|\bjava\b|\bkotlin\b|\bswift\b|\brust\b|\bgolang\b|\bc\+\+|\bc#|\bphp\b|\bruby\b|\bperl\b|\bpowershell\b|\bbash\b|\bdart\b|\bdotnet\b|\b\.net\b|\blua\b',
    'game_engine': r'\bunity\b|unreal\s*engine|\bgodot\b|\bpygame\b|\bphaser\b|\blove2d\b|\bgamemaker\b',
    'data_processing': r'\bpandas\b|\bpolars\b|\bnumpy\b|\bspark\b|\bdask\b|\bdbt\b|\bmatplotlib\b|\bscipy\b|\bexcel\b',
    'robotics': r'\bros\s*2?\b|\bros2\b|\bnav2\b|\bmoveit\b',
    'embedded': r'\barduino\b|\besp32\b|\bstm32\b|\bmicropython\b|\bfreertos\b|\bzephyr\b',
}
_PLACEHOLDER = re.compile(r'^(?:미정|없음|불명|추후\s*(?:결정|검토|선정)|선택\s*예정|tbd|todo|unknown|none|null|n/?a|[-?]+)$', re.I)


# 문자열에 지정한 명시적 패턴이 있는지 검사한다.
def _match(pattern, value):
    return bool(re.search(pattern, value or '', re.I))


# 명시된 기술 영역 이름과 보조 영역을 내부 기술 역할로 연결한다.
def _area_roles(area):
    text = (area or '').strip().lower()
    if text in ROLE_LABELS:
        return {text}
    matches = {role for role, pattern in AREA_PATTERNS.items() if _match(pattern,text)}
    if matches & AUX_ROLES:
        return matches & AUX_ROLES
    if _match(r'풀\s*스택|full[- ]?stack',text):
        matches.update(('frontend','backend'))
    return matches


# 기술 선택 행을 역할로 분류하고 생소한 기술명은 명시된 영역을 사용한다.
def technology_roles(technology):
    choice = technology.get('choice') if isinstance(technology,dict) else technology.choice
    area = technology.get('area') if isinstance(technology,dict) else technology.area
    if not isinstance(choice,str) or not choice.strip() or _PLACEHOLDER.fullmatch(choice.strip()):
        return set()
    text=choice.strip()
    declared=_area_roles(area)
    known={role for role, pattern in CHOICE_PATTERNS.items() if _match(pattern,text)}
    
    
    
    if known & AUX_ROLES and not known & CORE_ROLES:
        if known == {'cache'} and _match(r'\bredis\b',text) and declared in ({'database'},{'async_jobs'}):
            return set(declared)
        return known & AUX_ROLES
    if _match(r'\b(?:firebase|supabase)\b', text) and not known:
        known={'backend','database','authentication'}
    if _match(r'\b(?:next(?:\.js|js)|nuxt(?:\.js|js)?)\b',text) and 'backend' in declared:
        known.add('backend')
    if 'backend' in known and _match(r'내장\s*인증|built[- ]in\s*auth|\bauth(?:entication)?\b',text):
        known.add('authentication')
    
    if declared & AUX_ROLES:
        return declared & AUX_ROLES
    
    
    if declared and known:
        compatible=declared & known
        if 'runtime' in known and declared & {'frontend','backend','runtime','embedded'}:
            compatible |= declared & {'frontend','backend','runtime','embedded'}
        return compatible or known
    if known:
        return known
    
    if text.lower() in ROLE_LABELS or _match(r'^(?:프론트\s*엔드|백\s*엔드|데이터\s*베이스|db|인증|런타임|프레임워크|라이브러리|기술(?:\s*스택)?|미정|(?:rest\s*)?api|서버|frontend|backend|database|authentication|runtime|framework|library|language|technology)$',text):
        return set()
    return declared or {'other'}


# 미사용·제외·선택 후보로 명시된 문장을 확정 구성 판정에서 제외한다.
def _positive_parts(value):
    if not isinstance(value,str):
        return []
    parts=re.split(r'[\n;。.!?]+', value)
    return [p.strip() for p in parts if p.strip() and not _match(
        r'(?:사용|도입|구현|제공|지원|필요)\s*(?:하지\s*않|안\s*함|없|하지\s*말)|(?:사용|도입|구현|제공|지원)\s*제외|(?:제외|미사용|불필요|선택\s*사항|추후\s*검토|not\s+(?:required|supported)|no\s+(?:backend|database|server))\s*(?:$|[,.])',p)]


_EXTERNAL_INTEGRATION = re.compile(
    r'외부\s*(?:api|시스템|서비스)\s*(?:을|를|와|과|에)?\s*(?:연동|호출|접근)'
    r'|(?:결제|지도|날씨)\s*api\s*(?:을|를)?\s*(?:연동|호출)'
    r'|외부\s*[^.!?\n]{0,30}?(?:서비스|시스템|api)[^.!?\n]{0,12}?연동'
    r'|third[- ]party\s*(?:api|integration)|webhook\s*(?:연동|수신)', re.I)
_NEGATED_INTEGRATION = re.compile(
    r'\s*(?:(?:은|는|이|가|도|을|를)\s*)?'
    r'(?:없|불필요|필요\s*(?:없|하지\s*않)|(?:안\s*(?:함|한다)|하지\s*(?:않(?!으면|을\s*경우)|말)))')


# 요구사항이 외부 시스템 연동 기술을 필요로 하는지 확인한다.
def _requires_external_integration(text):
    # 부정 표현은 같은 구절의 연동에만 적용해 다른 연동 요구를 보존한다.
    return any(not _NEGATED_INTEGRATION.match(clause, match.end())
               for clause in text.splitlines()
               for match in _EXTERNAL_INTEGRATION.finditer(clause))


# 저장 정책에 명시된 보관·삭제 기한이 있는지 확인한다.
def _timed_retention_required(value):
    duration = r'(?<![0-9])[1-9][0-9]*\s*(?:년|개월|달|주|일|시간|분|초)\s*(?:동안|경과\s*(?:후|시)?|이후|후|간)'
    english = r'\b(?:after|for)\s+[1-9][0-9]*\s+(?:years?|months?|weeks?|days?|hours?|minutes?|seconds?)\b'
    
    
    
    memory_only = (r'(?:메모리\s*(?:에|에서)?\s*(?:만|임시)|메모리\s*전용|'
                   r'\bin[- ]memory\s+only\b)')
    negative = (r'(?:저장|보관|삭제|파기|유지)\s*(?:을|를)?\s*(?:하지\s*않|안\s*함|하지\s*말)|'
                r'저장\s*없음|무저장|'
                r'\b(?:not|never|do not|does not|without)\s+(?:store|retain|save|persist|delete)\b')
    if not isinstance(value, str):
        return False
    for sentence in re.split(r'[\n;。.!?]+', value):
        if _match(memory_only, sentence):
            continue
        for part in re.split(r'(?:하되|하지만|그러나|다만|\bbut\b|\bwhereas\b)', sentence, flags=re.I):
            for clause in _positive_parts(part):
                if _match(negative, clause):
                    continue
                if (_match(duration + r'[^,;]{0,45}(?:보관|저장|유지|삭제|파기)', clause)
                        or _match(r'\b(?:retain|keep|store|delete|purge|erase)\b[^,;]{0,100}' + english, clause)
                        or _match(english + r'[^,;]{0,80}\b(?:retain|keep|store|delete|purge|erase)\b', clause)):
                    return True
    return False


# 아직 기술 선택이 확정되지 않은 영역을 찾는다.
def pending_technology_areas(document):
    roles = set()
    notes = (document.get('policies') or {}).get('open_considerations') or []
    for note in notes if isinstance(notes, list) else [notes]:
        if not isinstance(note, str) or not note.startswith('기술 영역: '):
            continue
        area, separator, remainder = note[len('기술 영역: '):].partition(' / 사용 기술: ')
        choice = remainder.partition(' / 선택 이유: ')[0].strip()
        if separator and area.strip() and (choice.casefold() in {'미정(원문 공란)', '미확정', '검토 중'} or _PLACEHOLDER.fullmatch(choice)):
            roles.update(_area_roles(area))
    return roles


# 출시 포함 기능과 확정 구성에서 필요한 최소 기술 영역을 계산한다.
def required_technology_areas(document):
    scope=document.get('release_scope') or {}
    platforms=' '.join(str(p) for p in (scope.get('supported_platforms') or []))
    project=str(scope.get('project_type') or '')
    components=str(scope.get('service_components_and_integrations') or '')
    execution=str(scope.get('access_install_and_run') or '')
    storage_policy=(document.get('data_rules') or {}).get('storage_and_management') or ''
    features=[f for f in scope.get('features',[]) if f.get('included_in_release') is True]
    feature_text='\n'.join(p for f in features for key in ('name','behavior_and_value')
                           for p in _positive_parts(f.get(key)))
    technical='\n'.join(_positive_parts(project)+_positive_parts(components))
    combined='\n'.join((platforms,technical,feature_text))
    raw_included='\n'.join(str(f.get('behavior_and_value') or '') for f in features)
    roles=pending_technology_areas(document)
    web=_match(r'브라우저|웹\s*(?:서비스|사이트|앱|화면)|\bweb\b|\bbrowser\b|반응형\s*웹|(?<![가-힣])웹(?![가-힣])',platforms+' '+' '.join(_positive_parts(project)))
    ui=web or _match(r'안드로이드|\bandroid\b|\bios\b|모바일\s*앱|데스크톱\s*앱|\bgui\b|사용자\s*화면|사용자\s*인터페이스',platforms+' '+technical)
    api_only=_match(r'api\s*전용|api\s*(?:서버|서비스)\s*전용|headless|api[- ]only|ui\s*없|화면\s*없',project)
    if _match(r'api\s*(?:서버|서비스)|\brest\s*api\b',project) and not _match(r'브라우저|웹\s*(?:화면|서비스|앱)|프론트\s*엔드|사용자\s*화면|\bui\b',platforms+' '+project):
        api_only=True
    local_only=_match(r'서버\s*(?:는|가|를|이)?\s*(?:없이|불필요|미사용|없음|필요\s*없|(?:사용|구축|구현)하지\s*않)|정적\s*웹|정적\s*사이트|로컬\s*전용|오프라인\s*전용|client[- ]only|static\s*(?:web|site)|local[- ]only', '\n'.join((project,components,raw_included)))
    if ui and not api_only:
        roles.add('frontend')
    if _match(r'프론트\s*엔드|프런트\s*엔드|front[- ]?end',technical):
        roles.add('frontend')
    if _match(r'백\s*엔드|back[- ]?end|서버\s*(?:측|에서|개발|처리|api|프레임워크)|rest\s*api|풀\s*스택|full[- ]?stack|api\s*(?:서버|서비스)|서버\s*관리\s*세션',technical) or _match(r'서버\s*(?:에서|측|로\s*전송)|백\s*엔드|rest\s*api|서버\s*관리\s*세션',feature_text):
        roles.add('backend')
    auth=_match(r'로그인|로그아웃|회원가입|사용자\s*인증|계정\s*인증|접근\s*권한|역할별\s*권한|권한\s*관리|인증\s*(?:및|·|/)?\s*인가|authentication|authorization|\bsso\b',combined)
    storage=_match(r'데이터\s*베이스|\bdb\b|영속|지속\s*저장|저장소|보관\s*기간|자동\s*삭제|저장(?:한다|하고|할|되|기능|한다|$)|기록\s*(?:생성|관리|저장|한다|된다)|이력\s*(?:조회|관리|저장|기록)|데이터\s*저장|\bpersist(?:ent|ence)?\b|\bdatabase\b',technical+'\n'+feature_text+'\n'+'\n'.join(_positive_parts(storage_policy)))
    storage = storage or _timed_retention_required(storage_policy)
    if auth:
        roles.add('authentication')
    if storage:
        roles.add('database')
    
    
    shared=_match(r'관리자|다른\s*(?:사용자|직원|회원)|여러\s*(?:사용자|직원|회원)|다중\s*사용자|공유\s*(?:데이터|상태)|동시\s*(?:요청|처리|접속|승인)|공용|multi[- ]user',feature_text)
    declared_web_service=_match(r'웹\s*(?:서비스|앱)|web\s*(?:service|app)',project) and not api_only
    if not local_only and (ui and (auth or (storage and shared) or declared_web_service) or api_only):
        roles.add('backend')
    if _match(r'인공지능|머신\s*러닝|딥\s*러닝|\bai\s*(?:기능|에이전트|모델|agent|service)|\bllm\b|강화\s*학습|생성형\s*ai|추론\s*모델|machine\s*learning|deep\s*learning',technical+'\n'+feature_text):
        roles.add('ai_ml')
    if _requires_external_integration(technical+'\n'+feature_text):
        roles.add('integration')
    if _match(r'\bcli\b|명령줄|콘솔\s*프로그램|스크립트|배치\s*프로그램|커맨드\s*라인|command[- ]line',platforms+' '+technical):
        roles.add('runtime')
    if _match(r'게임\s*(?:개발|서비스|프로그램|앱|엔진)|^게임$|\bgame\b',project):
        roles.add('game_engine')
    if _match(r'데이터\s*(?:분석|처리)\s*(?:프로그램|도구|시스템)?|data\s*(?:analysis|processing)',project):
        roles.update(('runtime','data_processing'))
    if _match(r'로봇\s*(?:제어|자율주행|시스템)|robotics',project+' '+technical):
        roles.add('robotics')
    if _match(r'임베디드|펌웨어|embedded|firmware',project+' '+technical):
        roles.add('embedded')
    
    
    if 'ai_ml' in roles and not roles & {'frontend','backend','game_engine','embedded'}:
        roles.add('runtime')
    
    
    
    explicit_aux=dict(AREA_PATTERNS)
    explicit_aux['testing']=r'테스트\s*(?:도구|프레임워크|라이브러리)|test(?:ing)?\s*(?:tool|framework)'
    explicit_aux['deployment']=r'배포\s*(?:도구|기술|플랫폼|프레임워크)|deployment\s*(?:tool|platform)'
    explicit_aux['design']=r'디자인\s*(?:도구|라이브러리)|design\s*tool'
    for clause in _positive_parts(components)+_positive_parts(execution)+_positive_parts(project)+_positive_parts(feature_text):
        if not _match(r'필수|반드시|의무|\bmust\b|\brequired\b|지정해야|선정해야',clause):
            continue
        if not _match(r'사용|도입|선정|선택|구축|적용|지정|use|select|implement|채택',clause):
            continue
        for role in AUX_ROLES:
            if _match(explicit_aux[role],clause):
                roles.add(role)
    if not roles & CORE_ROLES:
        roles.add('implementation')
    return sorted(roles)


# 사용자가 확정한 기술 선택으로 충족된 영역을 수집한다.
def covered_technology_areas(technology):
    covered=set()
    for entry in technology or []:
        roles=technology_roles(entry)
        covered.update(roles)
        if roles & (CORE_ROLES - {'authentication','integration','database','implementation'}):
            covered.add('implementation')
    return covered


# 개발 단계 등으로 명시적으로 결정을 미룬 기술 영역을 수집하며 도구를 확정하지 않는다.
def deferred_technology_areas(document,state=None):
    values=(document.get('policies') or {}).get('open_considerations') or []
    if isinstance(values,str):
        values=[values]
    deferred=set()
    for value in values:
        if not isinstance(value,str):
            continue
        for clause in re.split(r'[\n;。.!?]+',value):
            if (not _match(r'(?:구현|기술|방식|도구|스택|플랫폼|언어|엔진|프레임워크|라이브러리)',clause)
                    or not _match(r'(?:개발|구현|설계|후속|다음|추후|나중)',clause)
                    or not _match(r'(?:결정|선정|선택|확정)',clause)
                    or not _match(r'(?:미정|보류|유보|추후|나중|단계|이후)',clause)
                    or _match(r'(?:미정|보류|유보).{0,10}(?:않|말)|(?:결정|확정).{0,8}(?:않|말)|[?？]|예를\s*들|예시|(?:결정|선정|선택|확정)할지|모른|불명',clause)):
                continue
            deferred.update(_area_roles(clause))
    
    
    if state is not None:
        for area,decision in state.technology_decisions.items():
            if decision.status=='deferred':deferred.add(area)
            else:deferred.discard(area)
    return sorted(deferred)


# 필수 기술 영역 가운데 확정 선택이나 명시적 유보가 없는 부분을 계산한다.
def missing_technology_areas(document,state=None):
    required=set(required_technology_areas(document))
    stack=(document.get('release_scope') or {}).get('tech_stack') or []
    return sorted(required-covered_technology_areas(stack)-set(deferred_technology_areas(document,state)))


# 추천 요청에서 명시한 기술 영역과 전체 추천 범위를 구분한다.
def requested_technology_areas(text):
    roles=set()
    
    
    for part in re.split(r',|;|\s+및\s+|\s+그리고\s+|(?:와|과)\s+',text or ''):
        matches={r for r,p in AREA_PATTERNS.items() if _match(p,part)}
        if matches & AUX_ROLES:
            matches &= AUX_ROLES
        if not matches:
            matches={r for r,p in CHOICE_PATTERNS.items() if _match(p,part)}
        roles.update(matches)
    return sorted(roles)
