# 실제 유료 API 호출 없이 CRUD와 근거·변경 범위를 검사한다.
from copy import deepcopy
import json
from pathlib import Path

import pytest

from core.data_requirement_read import required_display, named_conditional_lines
from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, source_evidence, review_segments
from core.planning_schema import Change, Target, TurnOperation, TurnPlan, TurnReview, TurnRepair
from core.read_queries import read_message
from core.read_targets import read_targets
from core.request_planning import RequestPlan, RequestAction, RequestReview
from core.review_transport import expand_review_payload
from core.semantic_transport import expand_semantic_payload
from extraction.unified_validation import validate_candidate_transition, review_targets, exact_receipt
from extraction.unified_correction import review_issue_names_target
from storage.file_reader import read_document
from tests.test_parser_initial_integration import WireClient, project, ROOT, events
from tests.test_gpt_runtime import response


class CRUDWireClient(WireClient):
    def create(self, **kwargs):
        # GPT falls back to guided JSON for these contracts. Identify the actual
        # task from the transmitted developer instructions, not from user text.
        prompt=kwargs['input'][0]['content']
        phrases={
            "너는 기획 Agent의 자연어 작업 해석기다.": "RequestPlan",
            "원문과 현재 상태를 대조하여 Agent 작업 계획의 의미를 독립 검토한다.": "RequestReview",
            "작업: 기존 프로젝트에 대한 현재 입력의 의도와 의미를 해석하고 변경안을 작성한다.": "TurnPlan",
            "작업: 현재 원문과 기존 requirements를 바탕으로 plan 및 candidate_requirements를 독립적으로 검토한다.": "TurnReview",
            "작업: 검토에서 발견한 오류만 수정하는 부분 교정안을 작성한다.": "TurnRepair",
        }
        name=next((v for k,v in phrases.items() if k in prompt),None)
        if name is None:
            return super().create(**kwargs)
        wire=kwargs['input'][1]['content']
        payload=json.loads(wire.split("\n",1)[1].rsplit("\n",1)[0])
        self.calls.append((name,deepcopy(payload),deepcopy(kwargs)))
        answer=self.handlers[name](payload)
        if isinstance(answer,Exception): raise answer
        if hasattr(answer,"model_dump"): answer=answer.model_dump(mode="json")
        return response(json.dumps(answer,ensure_ascii=False))
from updates.answer_flow import process_turn

P = 'data_rules.fields'
POLICY = 'data_rules.storage_and_management'
CONDITIONS = 'data_rules.input_validation'


def initial(tmp_path, client=None, example='05-lost-property-report.txt'):
    client = client or WireClient()
    p = project(tmp_path, client, questions=False)
    message = p.turn(read_document(str(ROOT/'examples'/example)))
    assert p.read().source_review_status == 'verified', message
    return p, client


def find_row(state, label):
    return next(k for k,r in state.rows.items() if r.path==P and r.label==label)


def op(action,path,text,value=None,item=None,previous_text=None):
    return TurnOperation(action=action,path=path,item=item,value=value,quotes=[text],previous_text=previous_text)


def plan(*ops):
    return TurnPlan(intent='requirements',operations=list(ops))


def unpack(payload):
    return expand_review_payload(expand_semantic_payload(payload))


def positive_review(payload):
    payload=unpack(payload)
    targets=payload['required_review_targets']
    # Test handler certifies ONLY the explicitly asserted expected candidate.
    evidence=payload['candidate_evidence']
    assert targets and set(targets)==set(evidence)
    for key in targets:
        assert evidence[key]['after_current_evidence'] or key in payload['removed_targets'], key
    refs=[dict(path=k.partition('@')[0],item=k.partition('@')[2] or None) for k in targets]
    return TurnReview(valid=True,issues=[],reviewed_targets=targets,coverage=[dict(source_ref=i,facts=[dict(
        description=s,disposition='represented',targets=refs)]) for i,s in enumerate(payload['source_segments'])])


def test_actual_graph_crud_wire_and_persistence(tmp_path):
    client=CRUDWireClient()
    p,_=initial(tmp_path,client)
    baseline=p.read(); original=p.template.export(baseline)
    assert len(original['data_rules']['fields'])==5
    client.handlers.update({
        'RequestPlan':lambda raw: RequestPlan(actions=[RequestAction(action='read',query_kind='retention',source_text=unpack(raw)['source_text']) if unpack(raw)['source_text']=='보관 정책 보여줘.' else RequestAction(action='requirements',source_text=unpack(raw)['source_text'])]),
        'RequestReview':lambda raw: RequestReview(valid=True,issues=[],reviewed_action_indices=list(range(len(unpack(raw)['plan']['actions'])))),
    })
    def run(text, operations, expected):
        def review(raw):
            payload=unpack(raw)
            expected(payload['candidate_requirements'])
            return positive_review(raw)
        client.handlers['TurnPlan']=lambda raw: plan(*operations)
        client.handlers['TurnReview']=review
        old=p.read()
        start=len(client.calls)
        result=p.chat(text)
        assert result['actions'][0]['status']=='success', result
        new=p.read()
        expected(p.template.export(new))
        assert new.source_review_status=='verified'
        assert new.public_ids==baseline.public_ids
        assert new.changes[:len(old.changes)]==old.changes
        assert [x for x,_,_ in client.calls[start:] if x in ('TurnPlan','TurnReview','TurnRepair')]==['TurnPlan','TurnReview']
        assert json.loads(p.output_path.read_text(encoding='utf-8'))==p.template.export(new)
        from core.rule_catalog import expand_requirements
        assert expand_requirements(json.loads(p.rules_path.read_text(encoding='utf-8')))==p.template.export(new)
        return new
    text='반환 완료 신고의 보관 기간을 45일에서 30일로 변경해 줘.'
    def updated(d):
        assert d['data_rules']['storage_and_management']==original['data_rules']['storage_and_management'].replace('45일','30일')
    after=run(text,[op('replace',POLICY,text,'30일',previous_text='45일')],updated)
    assert review_targets(baseline,after)=={POLICY}
    start=len(client.calls); snapshot=after.model_dump()
    answer=p.chat('보관 정책 보여줘.')
    assert '30일' in answer['message'] and '45일' not in answer['message']
    assert p.read().model_dump()==snapshot
    assert client.contracts[start:] in ([],['RequestPlan','RequestReview'])
    start=len(client.calls)
    answer=p.chat('조건부 필수 데이터 항목과 각각의 필수 조건을 알려줘.')
    assert '반환 완료 시 필수' in answer['message']
    assert p.read().model_dump()==snapshot and len(client.calls)==start
    text='반환 확인 메모 데이터 항목을 추가해 줘. 용도는 반환 확인 기록, 출처는 총무 담당자 입력, 형식은 문자열, 필수 여부는 아니오, 관련 기능은 물품 반환 기록이야.'
    vals={'name':'반환 확인 메모','purpose':'반환 확인 기록','source':'총무 담당자 입력','format_and_structure':'문자열','required':False,'related_features':['FEAT-002']}
    def added(d):
        updated(d); row=next(r for r in d['data_rules']['fields'] if r['name']==vals['name']); assert row==vals
    after=run(text,[op('record',P+'.'+k,text,v,item='new_memo') for k,v in vals.items()],added)
    new_id=find_row(after,vals['name'])
    assert all(k.endswith('@'+new_id) for k in review_targets(baseline,after)-{POLICY})
    text='반환 확인 메모 데이터 항목을 삭제해 줘.'
    def removed(d):
        updated(d); assert d['data_rules']['fields']==original['data_rules']['fields']
    after=run(text,[op('remove_item',P,text,item=new_id)],removed)
    assert new_id not in after.rows
    assert after.next_row>int(new_id[1:])
    final=deepcopy(original); final['data_rules']['storage_and_management']=original['data_rules']['storage_and_management'].replace('45일','30일')
    assert p.template.export(after)==final
    from main import Project
    assert Project(p.directory.parent,p.state_path.stem,p.template,p.processor).read()==after


@pytest.mark.parametrize('action',['rename','delete','boolean'])
def test_named_conditional_mutations_are_reviewed_and_only_target_row_changes(tmp_path,action):
    p,_=initial(tmp_path)
    before=p.read(); row=find_row(before,'반환 기록 시각')
    old=p.template.export(before); policy=old['data_rules']['input_validation']
    assert '반환 기록 시각: 반환 완료 시 필수' in policy
    if action=='rename':
        text='반환 기록 시각의 항목명을 반환 완료 일시로 변경해 줘.'
        operation=op('replace',P+'.name',text,'반환 완료 일시',item=row)
        expected='반환 완료 일시: 반환 완료 시 필수'
    elif action=='delete':
        text='반환 기록 시각 데이터 항목을 삭제해 줘.'
        operation=op('remove_item',P,text,item=row)
        expected=None
    else:
        text='반환 기록 시각은 항상 필수로 변경해 줘.'
        operation=op('replace',P+'.required',text,True,item=row)
        expected=None
    seen=[]
    def review(raw):
        seen.append(raw)
        assert CONDITIONS in raw['required_review_targets']
        value=raw['candidate_requirements']['data_rules']['input_validation']
        assert '반환 기록 시각: 반환 완료 시 필수' not in value
        assert policy.splitlines()[0] in value
        if expected: assert expected in value
        return positive_review(raw)
    p.processor.plan_turn=lambda _:plan(operation)
    p.processor.review_turn=review
    out=process_turn(p.processor,before,text,budget=RecoveryBudget(remaining=0))
    assert not out.input_rejected and out.source_review_verified, out.reviews
    assert len(seen)==1 and before==p.read()
    assert all(k==CONDITIONS or k.endswith('@'+row) for k in review_targets(before,out.state))
    if action=='rename':
        new=next(r for r in p.template.export(out.state)['data_rules']['fields'] if r['name']=='반환 완료 일시')
        assert required_display(new,p.template.export(out.state)['data_rules']['input_validation'])=='조건부 필수 (반환 완료 시 필수)'
    if action=='delete': assert row not in out.state.rows
    if action=='boolean': assert out.state.cells[P+'.required@'+row].value is True


@pytest.mark.parametrize('example,expected',[('05-lost-property-report.txt',1),('04_internal_facility_repair_verified.txt',4)])
def test_parser_named_condition_read_paths_no_mutation(tmp_path,example,expected):
    p,c=initial(tmp_path,example=example); before=p.read(); doc=p.template.export(before)
    msg,status=read_message(p.template,before,'조건부 필수 데이터 항목 알려줘.')
    assert status=='success' and len(msg.splitlines()[1:])==expected and all('필수' in l for l in msg.splitlines()[1:])
    targets=read_targets(doc)
    assert sum(isinstance(v,str) and v.startswith('조건부 필수') for _,v in targets[P+'/*/required'].value)==expected
    assert p.read()==before and c.contracts==['UnifiedReviewResponse']


@pytest.mark.parametrize('mode',['old_only','wrong_source','wrong_window','no_journal','wrong_journal','valid_write','valid_delete'])
def test_shared_transition_requires_exact_current_evidence(tmp_path,mode):
    p,_=initial(tmp_path); before=p.read(); after=before.model_copy(deep=True)
    source=Source('앞부분. 보관 기간 변경. 뒷부분.')
    ref=source_evidence(source,0,len(source.text),['보관 기간 변경.'])[0]
    old=after.cells[POLICY].model_copy(deep=True)
    if mode in ('no_journal','wrong_journal','valid_delete'):
        del after.cells[POLICY]
        if mode!='no_journal': after.changes.append(Change(target=Target(path=POLICY),before=old.value,after=None if mode=='valid_delete' else '다른 값',evidence=[ref]))
    else:
        after.cells[POLICY].value='새 값'
        if mode!='old_only': after.cells[POLICY].evidence=[ref.model_copy(update={'source':'wrong.txt'}) if mode=='wrong_source' else ref]
    if mode.startswith('valid_'):
        validate_candidate_transition(p.template,before,after,source)
    else:
        with pytest.raises(ValueError): validate_candidate_transition(p.template,before,after,source,0,3 if mode=='wrong_window' else len(source.text))
    assert p.read()==before


@pytest.mark.parametrize('accept',[True,False])
def test_actual_wire_partial_repair_or_rollback(tmp_path,accept):
    client=CRUDWireClient(); p,_=initial(tmp_path,client); before=p.read()
    text='반환 완료 신고의 보관 기간을 45일에서 30일로 변경해 줘.'
    good_value=before.cells[POLICY].value.replace('45일','30일')
    bad_value=good_value.replace('자동 삭제 대상에서 제외한다','자동 삭제 대상에 포함한다')
    assert good_value!=bad_value
    bad=op('replace',POLICY,text,bad_value)
    good=op('replace',POLICY,text,good_value)
    client.handlers['TurnPlan']=lambda _:plan(bad)
    def review(raw):
        payload=unpack(raw); val=payload['candidate_requirements']['data_rules']['storage_and_management']
        verdict=positive_review(raw)
        if val!=good_value or not accept:
            verdict.valid=False; verdict.issues=[POLICY+': 요청한 30일과 일치하지 않음']
        return verdict
    def repair(raw):
        payload=unpack(raw)
        assert payload['allowed_targets']==[{'path':POLICY,'item':None}]
        return TurnRepair(replacements=[dict(operation_index=0,operation=good)])
    client.handlers.update({'TurnReview':review,'TurnRepair':repair})
    result=process_turn(p.processor,before,text,budget=RecoveryBudget(remaining=4))
    assert 'TurnRepair' in client.contracts
    assert p.read()==before
    if accept:
        assert result.source_review_verified and not result.input_rejected, result.reviews
        assert result.state.cells[POLICY].value==before.cells[POLICY].value.replace('45일','30일')
    else:
        assert result.input_rejected and result.state==before


@pytest.mark.parametrize('key,issue,expected',[
    ('data_rules.fields.name@R0001','data_rules.fields.name@R00010: 오류',False),
    ('data_rules.fields.name@R0001','data_rules.fields.name@R0001의 오류',True),
    ('data_rules.fields.name','data_rules.fields.name@R0001: 오류',False),
    ('data_rules.fields.name@R0001','대상(data_rules.fields.name@R0001)',True),
])
def test_repair_target_exact_address(key,issue,expected):
    assert review_issue_names_target(issue,key)==expected


def test_receipt_rejects_duplicates_or_missing_targets():
    assert exact_receipt(['a','b'],{'a','b'})
    assert not exact_receipt(['a','a','b'],{'a','b'})
    assert not exact_receipt(['a'],{'a','b'})


def test_named_condition_exact_scope():
    policy='값: 승인 시 필수\n값 추가: 승인 시 필수\n값: 확인 시 선택'
    assert named_conditional_lines('값',policy)==('값: 승인 시 필수','값: 확인 시 선택')
    assert named_conditional_lines('값 추가',policy)==('값 추가: 승인 시 필수',)
    assert not named_conditional_lines('다른 값',policy)


def test_name_separator_does_not_bind_another_rows_condition():
    policy='값: 세부: 승인 시 필수\n값: 09:00 이후 확인 시 필수'
    assert named_conditional_lines('값',policy)==('값: 09:00 이후 확인 시 필수',)
    assert named_conditional_lines('값: 세부',policy)==('값: 세부: 승인 시 필수',)
