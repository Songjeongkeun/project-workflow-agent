# 실제 프로젝트·LangGraph·GPT 전송 어댑터·상태 저장을 모의 응답으로 검사하며 유료 API는 호출하지 않는다.
import json
from copy import deepcopy
from pathlib import Path

import pytest

from core.planning_logic import Source
from core.planning_schema import Template
from core.rule_catalog import expand_requirements
from extraction.unified_validation import ReviewFinding, ReviewTarget
from main import Project
from planning_agent import build_processor
from providers.gpt.runtime import GPTSettings, GPTRuntime
from storage.file_reader import read_document
from storage.initial_parser import parse_initial_text
from tests.test_gpt_runtime import response
from tests.test_gpt_recovery import api_error
from tests.test_initial_registration import filled, upload
from tests.test_unified_validation import reply

ROOT = Path(__file__).resolve().parents[1]
FORM = ROOT / 'examples' / '04_internal_facility_repair_verified.txt'


class WireClient:
    def __init__(self, handlers=None):
        self.responses = self
        self.calls = []
        self.handlers = dict(handlers or {})

    def create(self, **kwargs):
        wire = kwargs['input'][1]['content']
        payload = json.loads(wire.split('\n', 1)[1].rsplit('\n', 1)[0])
        name = kwargs['text']['format'].get('name')
        if name is None:
            if 'allowed_targets' in payload:
                name = 'UnifiedCorrectionResponse'
            elif 'candidate_fields' in payload and 'parsed_slots' in payload:
                name = 'UnifiedReviewResponse'
            elif 'source_gap_candidates' in payload:
                name = 'QuestionPatch' if 'draft' in payload else 'Plan'
            else:
                name = 'unknown'
        self.calls.append((name, deepcopy(payload), deepcopy(kwargs)))
        if name in self.handlers:
            handler = self.handlers[name]
            answer = handler(payload) if callable(handler) else next(handler)
            if isinstance(answer, Exception):
                raise answer
            if hasattr(answer, 'model_dump'):
                answer = answer.model_dump(mode='json')
        elif name == 'UnifiedReviewResponse':
            answer = reply(payload).model_dump(mode='json')
        elif name == 'Plan':
            answer = dict(questions=[], existing_updates=[], queue_tiers=[])
        elif name == 'QuestionPatch':
            answer = dict(remove=[],add=[],cancel_closures=[],blocking_issues=[],revise_existing=[],
                          queue_tiers=[],invalid_draft_verdicts=[],source_gap_checks=[dict(
                              target=g['target'],disposition='defer',reason='모의 검토: 출처 결정은 별도 사용자 확인 사항이다.')
                              for g in payload.get('source_gap_candidates',[])])
        else:
            pytest.fail('unexpected model contract: ' + str(name))
        return response(json.dumps(answer, ensure_ascii=False))

    @property
    def contracts(self):
        return [name for name, _, _ in self.calls]


def project(root, client, *, mode='auto', questions=True):
    template = Template(ROOT/'templates'/'planning-template.json')
    processor = build_processor(template, provider='gpt')
    processor.model.runtime = GPTRuntime(GPTSettings('gpt-6-luna', schema_mode=mode), client=client)
    if not questions:
        # Focused boundary test. Other cases use real question generation and review.
        processor.assess = None
        processor.suggest = None
    return Project(root, 'PARSER_INITIAL', template, processor, diagnostics=True)


def events(p):
    return [json.loads(l) for l in p.last_diagnostic.read_text(encoding='utf-8').splitlines()]


def assert_new_route(p):
    trace = events(p)
    stages = [e['stage'] for e in trace]
    assert stages.count('unified_initial_parsed') == 1
    assert stages.count('unified_initial_finished') == 1
    assert next(e['data'] for e in trace if e['stage']=='initial_registration')['extraction_mode']=='python_parser_unified'
    model_stages = [e['data']['stage'] for e in trace if e['stage']=='model_stage_attempt']
    assert all(not s.startswith(('structured_extract','structured_review','structured_correct','completion_','review_recovered')) for s in model_stages)
    return trace


def test_registered_txt_native_wire_questions_and_persistence(tmp_path):
    client = WireClient()
    p = project(tmp_path/'project', client)
    document = upload(tmp_path, filled())
    msg = p.turn(document)
    state = p.read()
    assert state.initial_analysis_status == 'completed' and state.source_review_status == 'verified', msg
    assert client.contracts == ['UnifiedReviewResponse','Plan','QuestionPatch'], msg
    assert state.questions  # platform omitted in this form: deterministic mandatory fallback
    assert not state.assessment_pending
    assert p._registered_document(state).raw == document.raw
    data = p.template.export(state)
    assert expand_requirements(json.loads(p.rules_path.read_text(encoding='utf-8'))) == data
    assert [f['included_in_release'] for f in data['release_scope']['features']] == [True,False]
    assert data['data_rules']['fields'][0]['required'] is False
    assert set(data['data_rules']['fields'][0]['related_features']) == {f['id'] for f in data['release_scope']['features']}
    trace = assert_new_route(p)
    summary = next(e['data'] for e in trace if e['stage']=='gpt_http_summary')
    assert summary['attempts_by_stage'] == {'unified_review':1, 'simple_question_plan':1,'simple_question_review':1}
    reopened = Project(tmp_path/'project','PARSER_INITIAL',p.template,p.processor)
    assert reopened.read() == state
    assert not p.initial_resume_path.exists()


@pytest.mark.parametrize('encoding',['utf-8','utf-8-sig','cp949','utf-16'])
def test_registered_parser_uses_correct_coordinates_for_repeated_literals(tmp_path, encoding):
    text = filled().replace('우선순위: P1','우선순위: P0')
    p = project(tmp_path/'project', WireClient(), questions=False)
    document = upload(tmp_path, '\n'+text.replace('\n','\r\n'), encoding)
    msg = p.turn(document)
    assert p.read().source_review_status=='verified',msg
    state = p.read()
    parsed = parse_initial_text(document.text,p.template)
    slots = [s for s in parsed.slots if s.path=='release_scope.features.priority' and s.value=='P0']
    cells = [c for k,c in state.cells.items() if k.startswith('release_scope.features.priority@')]
    assert len(cells)==len(slots)==2
    assert [c.evidence[0].start for c in cells]==[s.start for s in slots]
    for c in state.cells.values():
        for e in c.evidence:
            assert e.quote==document.text[e.start:e.end] and e.digest==Source(document.text).digest
    assert_new_route(p)


@pytest.mark.parametrize('mode',['auto','guided'])
def test_all_form_examples_actual_graph_one_common_review(tmp_path,mode):
    for i,path in enumerate(sorted((ROOT/'examples').glob('*.txt'))):
        if path.name.startswith('ex_'):
            continue
        client = WireClient()
        p = project(tmp_path/str(i),client,mode=mode,questions=False)
        msg = p.turn(read_document(str(path)))
        # PASS here only proves graph/wire/structure, not independent semantic quality.
        assert p.read().source_review_status=='verified',(path.name,msg)
        assert client.contracts==['UnifiedReviewResponse']
        assert_new_route(p)
        original=read_document(str(path)).text
        parsed=parse_initial_text(original,p.template)
        assert len(client.calls[0][1]['parsed_slots'])==len(parsed.slots)
        assert client.calls[0][1]['source_text']==original


def facility_plan(payload):
    # 실패 기록의 기대 교정값을 사람이 작성한 테스트 데이터로 제공한다.
    findings=[]; upserts=[]
    fields=payload['candidate_fields']; slots=payload['parsed_slots']; seg=payload['source_segments']
    def source(part):
        return [s['index'] for s in seg if part in s['text']]
    def add(path,key,refs,quote,value):
        old=next((f for f in fields if f['path']==path and f['local_key']==key),None)
        t=ReviewTarget(path=path,local_key=key,action='upsert')
        findings.append(ReviewFinding(kind='missing',description='모의 대조: 원문 확정 조건 보존',source_indices=refs,
                                     field_indices=[] if old is None else [old['index']],targets=[t]))
        val=value if old is None else (old['value']+ '\n'+value if isinstance(old['value'],str) else [*old['value'],*(value if isinstance(value,list) else [value])])
        upserts.append(dict(path=path,local_key=key,value=val,mode='set',source_indices=refs,feature_keys=[]))
    extra='시설 및 계정 관리 화면은 이번 출시 범위에 포함하지 않는다.'
    add('release_scope.out_of_scope',None,source(extra),extra,['시설 및 계정 관리 화면'])
    clock='모든 시각은 서버에서 UTC 기준 초 단위로 저장하고 화면에서는 한국 표준시로 표시한다.'
    add('data_rules.storage_and_management',None,source(clock),clock,'모든 시각은 서버에서 UTC 기준 초 단위로 저장한다.')
    for f in fields:
        if f['path']=='user_experience.screens.displayed_information' and '생성 시각' in f['value']:
            add(f['path'],f['local_key'],source(clock),clock,'모든 시각은 화면에서 한국 표준시로 표시한다.')
    quote='시설 목록은 시설운영팀이 사전에 등록하고 활성 기술자 목록의 제공 방법은 미정이다.'
    facility=next(f for f in fields if f['path']=='data_rules.fields.name' and f['value']=='시설 코드')
    add('data_rules.fields.source',facility['local_key'],source(quote),quote,'시설 목록은 시설운영팀이 사전에 등록한다.')
    add('policies.open_considerations',None,source(quote),quote,'활성 기술자 목록의 제공 방법은 미정이다.')
    return reply(payload,findings),dict(remove=[],upsert=upserts)


def test_previous_failed_facility_file_graph_correction_and_saved_json(tmp_path):
    patches=[]
    def review_first(p):
        if patches:
            return reply(p)
        verdict, patch=facility_plan(p); patches.append(patch)
        return verdict
    client=WireClient({'UnifiedReviewResponse':review_first,'UnifiedCorrectionResponse':lambda p:patches[0]})
    p=project(tmp_path/'project',client,questions=False)
    doc=read_document(str(FORM));msg=p.turn(doc)
    state=p.read();assert state.source_review_status=='verified',msg
    assert client.contracts==['UnifiedReviewResponse','UnifiedCorrectionResponse','UnifiedReviewResponse'],msg
    data=p.template.export(state)
    assert len(data['release_scope']['features'])==7
    assert sum(len(f['done_criteria']) for f in data['release_scope']['features'])==14
    assert len(data['release_scope']['tech_stack'])==5
    assert len(data['user_experience']['screens'])==3 and len(data['data_rules']['fields'])==11
    for row in data['user_experience']['screens']:
        if '생성 시각' in row['displayed_information']:
            assert '한국 표준시' in row['displayed_information']
    rows={r['name']:r for r in data['data_rules']['fields']}
    assert '시설운영팀' in rows['시설 코드']['source']
    assert rows['요청자 계정 ID']['source'] is None
    for key in ['담당 기술자 계정 ID','작업 시작 시각','수리 결과','종료 시각']:
        assert rows[key]['required'] is None and key+': ' in data['data_rules']['input_validation']
    assert '90일' in data['data_rules']['storage_and_management'] and 'UTC' in data['data_rules']['storage_and_management']
    assert '활성 기술자 목록의 제공 방법은 미정이다.' in data['policies']['open_considerations']
    assert '시설 및 계정 관리 화면' in data['release_scope']['out_of_scope']
    assert expand_requirements(json.loads(p.rules_path.read_text(encoding='utf-8')))==data
    assert_new_route(p)


@pytest.mark.parametrize('mode',['uncertain','incomplete','auth','quota','503'])
def test_initial_failure_saves_blocked_draft_without_legacy_or_questions(tmp_path,mode):
    if mode=='auth':
        handler=lambda p: api_error(401)
    elif mode=='quota':
        handler=lambda p: api_error(429,code='insufficient_quota')
    elif mode=='503':
        handler=lambda p: api_error(503,headers={'Retry-After':'120'})
    elif mode=='incomplete':
        handler=lambda p: reply(p,reviewed_sources=[])
    else:
        handler=lambda p: reply(p,[ReviewFinding(kind='uncertain',description='모의 의미 판정 보류',source_indices=[0],field_indices=[],targets=[])])
    client=WireClient({'UnifiedReviewResponse':handler})
    p=project(tmp_path/'project',client)
    doc=upload(tmp_path,filled());msg=p.turn(doc)
    state=p.read();assert state.source_review_status=='failed',msg
    assert state.assessment_pending and state.cells
    assert state.initial_input_status=='accepted' and p._registered_document(state).raw==doc.raw
    assert not state.questions and not state.advisory_batches
    assert not state.documents
    assert p.chat('/handoff')['handoff_status']!='ready'
    assert all(c=='UnifiedReviewResponse' for c in client.contracts)
    assert len(client.calls)==(1 if mode in {'auth','quota','503'} else 2)


def test_no_legacy_fallback_for_invalid_registered_source(tmp_path):
    p=project(tmp_path/'project',WireClient(),questions=False)
    doc=upload(tmp_path,filled());p.register_initial_document(doc)
    state=p.read()
    with pytest.raises(ValueError):
        p.processor.run_core(state,'잘못된 양식',doc.name,initial_analysis=True)
    assert p.read()==state
