"""최초 추출의 영역 분할/근거 번호/관계 보존 회귀 검사. 실시간 모델 호출 없음."""
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from pydantic import ValidationError
from core.model_runtime import ModelError, RecoveryBudget
from core.object_contract import typed_contract, to_draft, EXTRACT_PROMPT, CORRECT_PROMPT, STRUCTURAL_CORRECT_PROMPT
from core.planning_logic import Source, review_segments
from core.planning_schema import Template, IDENTITIES, ProjectState, SYSTEM_OWNED_PATHS, validate_state
from extraction.initial_strategy import (initial_partitions, indexed_model_payload, feature_catalog,
    extract_initial_window, LONG_SOURCE_CHARS, LONG_SOURCE_SEGMENTS)
from extraction.structured_initial import StructuredDraft, StructuredField, StructuredVerdict, ingest_initial, inspect_candidate

ROOT = Path(__file__).resolve().parents[1]
F = 'release_scope.features.'
S = 'user_experience.screens.'
E = 'policies.exceptions.'
D = 'data_rules.fields.'
TEXT = ('회원은 자료를 신청할 수 있다. 신청 화면에서 자료 번호를 입력한다. '
        '중복 신청 시 기존 신청을 유지한다. 자료 번호를 항상 필수로 기록한다. '
        '철회할 때만 철회 사유를 입력해야 한다. 보관 기간은 14일이다. '
        '자료 신청은 P0이며 통계 기능은 P1으로 이번 출시에서 제외한다. '
        '중복 신청 시 기존 신청이 유지되어야 완료된다.')
SEGMENTS = review_segments(TEXT)


def field(path, value, index=0, key=None):
    return StructuredField(path=path, local_key=key, value=value, quotes=[SEGMENTS[index]])


class Stage2Tests(unittest.TestCase):
    def setUp(self):
        self.template = Template(ROOT/'templates'/'planning-template.json')
        self.payload = {'source_text': TEXT, 'fields': self.template.fields, 'identities': IDENTITIES,
                        'existing': {}, 'previous_context': '이전 문서의 값은 99일이다.'}
        self.long_payload = {**self.payload, 'source_text': TEXT+' '+('부가 설명이다. '*LONG_SOURCE_SEGMENTS)}
        self.core = StructuredDraft(fields=[field('overview.summary','자료 신청 서비스'),
            field(F+'name','자료 신청',key='apply'),field(F+'behavior_and_value','회원이 자료를 신청한다.',key='apply'),
            field(F+'priority','P0',6,'apply'),field(F+'included_in_release',True,6,'apply'),
            field(F+'done_criteria',['중복 신청 시 기존 신청 유지'],7,'apply'),
            field(F+'name','통계 기능',6,'stats'),field(F+'priority','P1',6,'stats'),
            field(F+'included_in_release',False,6,'stats'),field('release_scope.out_of_scope',['통계 기능'],6)])
        self.dependent = StructuredDraft(fields=[field(S+'screen_or_step','신청 화면',1,'screen'),
            field(S+'input_fields',['자료 번호'],1,'screen'),field(S+'related_features',['apply'],1,'screen'),
            field(E+'condition','중복 신청',2,'dup'),field(E+'system_response','기존 신청 유지',2,'dup'),
            field(E+'related_features',['apply'],2,'dup'),field(D+'name','자료 번호',3,'number'),
            field(D+'required',True,3,'number'),field(D+'related_features',['apply'],1,'number'),
            field(D+'name','철회 사유',4,'reason'),field(D+'purpose','철회할 때만 필수 입력',4,'reason'),
            field('data_rules.storage_and_management','14일 보관',5),
            field('release_plan.pre_launch_checks',['중복 신청 시 기존 신청 유지'],7)])

    def object_response(self, refs, quotes=(), value='자료 신청 서비스', indexed=True):
        schema,_ = typed_contract(self.template.fields, IDENTITIES, indexed=indexed)
        fact = dict(field='summary', value=value, quotes=list(quotes), mode='set')
        if indexed: fact['source_refs'] = refs
        return schema.model_validate({'sections':[{'section':'overview','facts':[fact]}],'rows':[]})

    def model(self, calls, *, dependent=None, review=None):
        def extract(payload):
            calls.append(payload)
            return self.core if payload['extraction_part']=='core' else (self.dependent if dependent is None else dependent)
        return SimpleNamespace(supports_partitioned_initial=True, structured_extract=extract,
            structured_review=review or (lambda _:StructuredVerdict(valid=True,issues=[])),
            structured_correct=lambda _:self.fail('정상 최초 추출을 복구하면 안 됨'))

    def test_exact_indexed_quote_conversion_and_evidence_offsets(self):
        draft=to_draft(self.object_response([0,1]),source_text=TEXT)
        self.assertEqual(draft.fields[0].quotes,SEGMENTS[:2])
        source=Source('앞 문서. '+TEXT);start=len('앞 문서. ')
        trial,report=inspect_candidate(self.template,ProjectState(),draft,source,start,len(source.text))
        self.assertFalse(report.issues)
        for evidence in trial.state.cells['overview.summary'].evidence:
            self.assertEqual(source.text[evidence.start:evidence.end],evidence.quote)
            self.assertEqual(evidence.digest,source.digest)
            self.assertGreaterEqual(evidence.start,start)

    def test_duplicate_reference_and_literal_quote_dedup(self):
        draft=to_draft(self.object_response([0,0,1],[SEGMENTS[0]]),source_text=TEXT)
        self.assertEqual(draft.fields[0].quotes,SEGMENTS[:2])

    def test_invalid_negative_large_and_missing_context_rejected(self):
        for refs,source in [([-1],TEXT),([len(SEGMENTS)],TEXT),([0],None)]:
            with self.subTest(refs=refs,source=source):
                with self.assertRaisesRegex(ValueError,'invalid_initial_source_ref'):
                    to_draft(self.object_response(refs),source_text=source)

    def test_ref_types_strict(self):
        for bad in (True,'0',0.5,None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValidationError):self.object_response([bad])

    def test_literal_quote_fallback_preserved(self):
        draft=to_draft(self.object_response([], [SEGMENTS[0]]),source_text=TEXT)
        self.assertEqual(draft.fields[0].quotes,[SEGMENTS[0]])
        legacy=to_draft(self.object_response([], [SEGMENTS[0]], indexed=False))
        self.assertEqual(draft,legacy)

    def test_number_does_not_bypass_missing_or_invalid_literal_evidence(self):
        for refs,quotes in [([],[]),([0],['원문에 없는 근거'])]:
            with self.subTest(refs=refs):
                draft=to_draft(self.object_response(refs,quotes),source_text=TEXT)
                result,report=inspect_candidate(self.template,ProjectState(),draft,Source(TEXT),0,len(TEXT))
                self.assertTrue(report.issues);self.assertFalse(result.state.cells)

    def test_old_patch_schema_has_no_source_refs(self):
        schema,patch=typed_contract(self.template.fields,IDENTITIES)
        self.assertNotIn('source_refs',str(schema.model_json_schema()))
        self.assertNotIn('source_refs',str(patch.model_json_schema()))
        self.assertNotIn('source_refs',CORRECT_PROMPT)
        self.assertNotIn('source_refs',STRUCTURAL_CORRECT_PROMPT)

    def test_numbered_payload_current_window_only(self):
        original=deepcopy(self.payload);payload=indexed_model_payload(self.payload)
        self.assertEqual(original,self.payload);self.assertNotIn('source_text',payload)
        self.assertEqual(payload['source_segments'],[dict(index=i,text=s) for i,s in enumerate(SEGMENTS)])
        self.assertEqual(payload['previous_context'],original['previous_context'])
        self.assertNotIn('99일',str(payload['source_segments']))

    def test_short_input_one_call_and_thresholds(self):
        self.assertEqual([p['extraction_part'] for p in initial_partitions(self.payload)],['all'])
        for text in ('가'*LONG_SOURCE_CHARS, '조건이다. '*LONG_SOURCE_SEGMENTS):
            self.assertEqual([p['extraction_part'] for p in initial_partitions({**self.payload,'source_text':text})],['core','dependent'])

    def test_partition_covers_exact_template_no_overlap(self):
        first,second=initial_partitions(self.long_payload)
        self.assertFalse(set(first['fields']) & set(second['fields']))
        self.assertEqual(set(first['fields']) | set(second['fields']),set(self.template.fields))
        self.assertEqual(set(first['identities']) | set(second['identities']),set(IDENTITIES))
        self.assertEqual(first['source_text'],second['source_text'])
        self.assertIn(F+'name',first['fields'])
        for path in (S+'related_features',E+'related_features',D+'related_features','release_plan.pre_launch_checks'):
            self.assertIn(path,second['fields'])

    def test_partition_schema_excludes_other_groups_and_system_fields(self):
        first,second=initial_partitions(self.long_payload)
        for part,bad_group in ((first,'user_experience.screens'),(second,'release_scope.features')):
            schema,_=typed_contract(part['fields'],part['identities'],indexed=True)
            with self.assertRaises(ValidationError):
                schema.model_validate({'sections':[],'rows':[{'collection':bad_group,'key':'x','facts':[]}]})
            self.assertIn('source_refs',str(schema.model_json_schema()))
            self.assertTrue(part['identities'])

    def test_feature_catalog_keys_and_values_not_fake_public_ids(self):
        catalog=feature_catalog(self.core)
        self.assertEqual([row['key'] for row in catalog],['apply','stats'])
        self.assertEqual(catalog[0]['name'],'자료 신청');self.assertFalse(catalog[1]['included_in_release'])
        self.assertNotIn('FEAT-',str(catalog))
        conflict=StructuredDraft(fields=[*self.core.fields,field(F+'name','다른 이름',key='apply')])
        self.assertEqual([row['key'] for row in feature_catalog(conflict)],['stats'])

    def test_long_two_calls_share_catalog_no_recovery_budget(self):
        calls=[];budget=RecoveryBudget(4);before=deepcopy(self.long_payload)
        result=extract_initial_window(self.model(calls),self.long_payload,budget,None)
        self.assertEqual([p['extraction_part'] for p in calls],['core','dependent'])
        self.assertEqual(calls[1]['feature_catalog'],feature_catalog(self.core))
        self.assertEqual(result.fields,self.core.fields+self.dependent.fields)
        self.assertEqual(budget.remaining,4);self.assertEqual(before,self.long_payload)

    def test_short_and_legacy_adapter_keep_single_call(self):
        for supports,payload in ((True,self.payload),(False,self.long_payload)):
            calls=[];budget=RecoveryBudget(4)
            model=SimpleNamespace(supports_partitioned_initial=supports,structured_extract=lambda p:(calls.append(p) or self.core))
            self.assertEqual(extract_initial_window(model,payload,budget,None),self.core)
            self.assertEqual(len(calls),1);self.assertEqual(budget.remaining,4)

    def test_retry_only_failed_dependent_part(self):
        calls=[];budget=RecoveryBudget(4)
        def extract(payload):
            calls.append(payload)
            if len(calls)==1:return self.core
            if len(calls)==2:raise ModelError('연결 오류',kind='connection')
            return self.dependent
        model=SimpleNamespace(supports_partitioned_initial=True,structured_extract=extract)
        result=extract_initial_window(model,self.long_payload,budget,None)
        self.assertEqual(result.fields,self.core.fields+self.dependent.fields)
        self.assertEqual([p['extraction_part'] for p in calls],['core','dependent','dependent'])
        self.assertEqual(budget.remaining,3)
        self.assertEqual(calls[1]['feature_catalog'],calls[2]['feature_catalog'])

    def test_out_of_scope_and_system_path_are_not_committed(self):
        for bad in (field('overview.summary','덮어쓰기'),field(S+'id','SCR-999',1,'screen')):
            with self.subTest(path=bad.path):
                calls=[];budget=RecoveryBudget(1)
                bad_draft=StructuredDraft(fields=[*self.dependent.fields,bad])
                with self.assertRaises(ModelError) as err:
                    extract_initial_window(self.model(calls,dependent=bad_draft),self.long_payload,budget,None)
                self.assertIn('initial_partition_out_of_scope:'+bad.path,err.exception.issues)
                self.assertEqual(budget.remaining,0);self.assertEqual(len(calls),3)

    def test_terminal_failure_does_not_save_first_part(self):
        base=ProjectState();calls=[]
        def extract(payload):
            calls.append(payload)
            if payload['extraction_part']=='core':return self.core
            raise ModelError('인증 실패',kind='request_rejected')
        model=SimpleNamespace(supports_partitioned_initial=True,structured_extract=extract)
        with self.assertRaises(ModelError):
            ingest_initial(SimpleNamespace(model=model,template=self.template,fields=self.template.fields),base,self.long_payload['source_text'],'source.txt')
        self.assertFalse(base.cells);self.assertFalse(base.rows);self.assertEqual(len(calls),2)

    def test_complete_partition_ingestion_preserves_ids_links_conditions_and_review(self):
        calls=[];reviews=[];budget=RecoveryBudget(4);base=ProjectState()
        model=self.model(calls,review=lambda p:(reviews.append(p) or StructuredVerdict(valid=True,issues=[])))
        result=ingest_initial(SimpleNamespace(model=model,template=self.template,fields=self.template.fields),
            base,self.long_payload['source_text'],'source.txt',budget=budget)
        self.assertTrue(result.source_review_verified);self.assertEqual(len(reviews),1);self.assertEqual(budget.remaining,4)
        self.assertEqual(base,ProjectState());validate_state(self.template,result.state)
        output=self.template.export(result.state);fid=output['release_scope']['features'][0]['id']
        self.assertEqual(output['user_experience']['screens'][0]['related_features'],[fid])
        self.assertEqual(output['policies']['exceptions'][0]['related_features'],[fid])
        self.assertEqual(output['data_rules']['fields'][0]['related_features'],[fid])
        self.assertIs(output['data_rules']['fields'][0]['required'],True)
        self.assertIsNone(output['data_rules']['fields'][1]['required'])
        self.assertIn('철회할 때만',output['data_rules']['fields'][1]['purpose'])
        self.assertEqual(output['release_scope']['features'][1]['priority'],'P1')
        self.assertIs(output['release_scope']['features'][1]['included_in_release'],False)
        self.assertEqual(output['release_scope']['features'][0]['done_criteria'],['중복 신청 시 기존 신청 유지'])
        self.assertEqual(output['release_plan']['pre_launch_checks'],['중복 신청 시 기존 신청 유지'])
        self.assertEqual(output['data_rules']['storage_and_management'],'14일 보관')

    def test_unknown_link_still_structurally_rejected(self):
        draft=StructuredDraft(fields=[*self.core.fields,*[f.model_copy(update={'value':['unknown']}) if f.path==S+'related_features' else f for f in self.dependent.fields]])
        result,report=inspect_candidate(self.template,ProjectState(),draft,Source(TEXT),0,len(TEXT))
        self.assertTrue(any('unknown_feature_reference' in e for e in report.issues));self.assertFalse(result.state.rows)

    def test_real_example_partition_covers_all_source_and_fields(self):
        text=(ROOT/'examples'/'ex_01.txt').read_text(encoding='utf-8').strip()
        parts=initial_partitions({**self.payload,'source_text':text})
        self.assertEqual(len(parts),2)
        for part in parts:
            received=indexed_model_payload(part)['source_segments']
            self.assertEqual([r['text'] for r in received],review_segments(text))
            self.assertEqual([r['index'] for r in received],list(range(len(received))))
            self.assertEqual(''.join(''.join(r['text'].split()) for r in received),''.join(text.split()))

    def test_diagnostic_records_complete_initial_draft_before_review(self):
        calls=[];events=[]
        result=extract_initial_window(self.model(calls),self.long_payload,RecoveryBudget(4),
                                      lambda e,d:events.append((e,d)))
        parts=[d for e,d in events if e=='structured_initial_extract_part']
        self.assertEqual([d['part'] for d in parts],['core','dependent'])
        captured=[d for e,d in events if e=='structured_initial_extracted']
        self.assertEqual(len(captured),1)
        self.assertEqual(captured[0]['draft'],result.model_dump(mode='json'))

    def test_real_example_problem_quotes_can_use_exact_source_indices(self):
        # 실제 사례의 인용 오류에 대한 회귀 검사이며 운영 코드의 도메인 규칙이 아니다.
        text=(ROOT/'examples'/'ex_01.txt').read_text(encoding='utf-8').strip()
        segments=review_segments(text)
        from extraction.structured_initial import resolve_initial_quote
        cases=[('일반 직원은 본인의 예약·대여·반납 이력만 볼 수 있고',40),
               ('장비별 사용 통계 대시보드는 P1로 분류하고 이번 출시에서 제외해.',63),
               ('대여 시 예약번호, 장비 자산번호, 대여 처리자 사번, 실제 대여 일시를 기록해.',32)]
        for wrong,index in cases:
            with self.subTest(index=index):
                self.assertIsNone(resolve_initial_quote(text,wrong))
                draft=to_draft(self.object_response([index]),source_text=text)
                self.assertEqual(draft.fields[0].quotes,[segments[index]])
                self.assertIn(segments[index],text)

    def test_existing_public_feature_id_remains_valid_in_second_window(self):
        first,report=inspect_candidate(self.template,ProjectState(),self.core,Source(TEXT),0,len(TEXT))
        self.assertFalse(report.issues)
        base=first.state
        fid=self.template.export(base)['release_scope']['features'][0]['id']
        later=StructuredDraft(fields=[field(S+'screen_or_step','신청 화면',1,'screen'),
                                      field(S+'related_features',[fid],1,'screen')])
        result,report=inspect_candidate(self.template,base,later,Source(TEXT),0,len(TEXT))
        self.assertFalse(report.issues)
        self.assertEqual(self.template.export(result.state)['user_experience']['screens'][0]['related_features'],[fid])
        self.assertFalse(self.template.export(base)['user_experience']['screens'])

    def test_prompt_covers_explicit_constraints_without_domain_specific_rules(self):
        for fragment in ('source_refs','feature_catalog','related_features','done_criteria','pre_launch_checks',
                         'post_launch_checks','P1','storage_and_management','조건부','개별 필드별','미결정'):
            self.assertIn(fragment,EXTRACT_PROMPT)
        self.assertNotIn('EquipFlow',EXTRACT_PROMPT)


if __name__=='__main__':unittest.main()
