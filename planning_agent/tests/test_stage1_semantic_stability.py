"""1단계 A-02~A-05의 교정 범위·조건부 필수·부분 검증 회귀 검사. API 호출 없음."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from core.model_runtime import RecoveryBudget
from core.object_contract import CORRECT_PROMPT, EXTRACT_PROMPT, STRUCTURAL_CORRECT_PROMPT, typed_contract, to_patch
from core.planning_logic import Source, review_segments
from core.planning_schema import IDENTITIES, ProjectState, Row, Template, validate_state
from extraction.structured_initial import (
    REVIEW_PROMPT, StructuredDraft, StructuredField, StructuredPatch, StructuredPatchTarget,
    SemanticTarget, apply_patch, inspect_candidate, ingest_initial, semantic_permissions,
    normalize_semantic_verdict, normalize_semantic_row_targets, semantic_clear_targets,
    normalize_semantic_nulls, filter_semantic_patch, salvage_semantic_patch,
)
from tests.test_refactor_runtime_and_review import issue, verdict, field

F = 'release_scope.features.'
D = 'data_rules.fields.'
S = 'data_rules.storage_and_management'
B = F+'behavior_and_value'
TEXT = ('문서 검색 및 조회 기능을 제공한다. 문서 조회 기능에서 검색 조건을 입력한다. '
        '문서 번호를 저장한다. 문서 삭제 시 사유를 필수로 입력한다. '
        '감사 기록은 2년간 보관한다. 회원만 문서를 검색할 수 있다. '
        '알림 수신은 선택 사항이다. 문서 번호는 항상 필수다.')
QUOTES = review_segments(TEXT)
KEY = '문서 검색·조회'
LABEL = '문서 검색 및 조회'
TEMPLATE = Path(__file__).resolve().parents[1]/'templates'/'planning-template.json'


class Stage1Tests(unittest.TestCase):
    def setUp(self):
        self.template = Template(TEMPLATE)
        self.source = Source(TEXT)
        self.count = len(QUOTES)
        self.base = ProjectState()
        self.draft = StructuredDraft(fields=[field('overview.summary','문서 서비스',QUOTES[0]),
            field(F+'name',LABEL,QUOTES[0],KEY),
            field(B,'문서를 검색하고 조회한다.',QUOTES[0],KEY),
            field(D+'name','문서 번호',QUOTES[2],'번호'),
            field(D+'required',True,QUOTES[2],'번호'),
            field(D+'source','원문에 없는 출처',QUOTES[2],'번호'),
            field(D+'name','삭제 사유',QUOTES[3],'사유'),
            field(D+'required',True,QUOTES[3],'사유'),
            field(D+'purpose','삭제 시 사유를 필수로 입력한다.',QUOTES[3],'사유'),
            field(D+'name','감사 기록',QUOTES[4],'로그'),
            field(D+'format_and_structure',QUOTES[4],QUOTES[4],'로그'),
            field(S,QUOTES[4],QUOTES[4]),
        ])
        self.trial,self.report=self.inspect(self.draft)
        self.assertFalse(self.report.issues)

    def inspect(self,draft):
        return inspect_candidate(self.template,self.base,draft,self.source,0,len(TEXT))

    def permissions(self,review,draft=None,state=None):
        draft = self.draft if draft is None else draft
        normalized = normalize_semantic_verdict(review,draft,self.template,state)
        allowed,warnings = semantic_permissions(normalized,self.template,self.count,draft=draft,existing_state=state)
        return normalized,allowed,warnings

    def clears(self,review,draft=None):
        draft = self.draft if draft is None else draft
        review,allowed,_=self.permissions(review,draft)
        return semantic_clear_targets(draft,allowed,review,self.template,self.count)

    def flow(self,review,patch,checked=None,draft=None,budget=1):
        draft = self.draft if draft is None else draft
        calls=[]; events=[]; reviews=iter([review, checked if checked is not None else verdict()])
        def check(payload):
            calls.append(('review',payload));return next(reviews)
        def correct(payload):
            calls.append(('correct',payload));return patch
        model=SimpleNamespace(structured_extract=lambda _:draft,structured_review=check,structured_correct=correct)
        result=ingest_initial(SimpleNamespace(model=model,template=self.template,fields=self.template.fields),
            self.base,TEXT,'stage1.txt',budget=RecoveryBudget(budget),trace=lambda e,d:events.append((e,d)))
        validate_state(self.template,result.state)
        self.assertEqual(self.base,ProjectState())
        return result,calls,events

    def test_display_label_resolves_to_exact_draft_key(self):
        review,allowed,_=self.permissions(verdict(issue(B,key=LABEL)))
        self.assertEqual(allowed,{(B,KEY,'upsert')})
        self.assertEqual(review.issues[0].targets[0].local_key,KEY)

    def test_connector_and_space_normalization_is_unique(self):
        for key in ('문서검색ㆍ조회','문서  검색 및 조회','문서 검색 · 조회'):
            with self.subTest(key=key):
                self.assertEqual(self.permissions(verdict(issue(B,key=key)))[1],{(B,KEY,'upsert')})

    def test_internal_and_public_ids_resolve_only_to_current_draft(self):
        rid=next(k for k,row in self.trial.state.rows.items() if row.path==F[:-1])
        public=self.trial.state.public_ids[rid]
        for key in (rid,public):
            self.assertEqual(self.permissions(verdict(issue(B,key=key)),state=self.trial.state)[1],{(B,KEY,'upsert')})
        # 과거 원문의 행 ID를 현재 초안의 임의 키와 연결해서는 안 된다.
        state=ProjectState(rows={'R9999':Row(path=F[:-1],label=KEY)})
        self.assertNotIn((B,KEY,'upsert'),self.permissions(verdict(issue(B,key='R9999')),state=state)[1])

    def test_alias_is_group_scoped_and_does_not_authorize_other_fields(self):
        review,allowed,_=self.permissions(verdict(issue(B,key=LABEL)))
        raw=StructuredPatch(upsert=[field(B,'검색 조건 입력',QUOTES[1],LABEL),field(F+'priority','P0',QUOTES[0],LABEL),
                                    field(D+'purpose','임의 값',QUOTES[2],LABEL)])
        normalized=normalize_semantic_row_targets(raw,self.draft,allowed,self.template)
        filtered,ignored=filter_semantic_patch(normalized,allowed)
        self.assertEqual([(x.path,x.local_key) for x in filtered.upsert],[(B,KEY)])
        self.assertEqual(len(ignored),2)
        self.assertEqual(raw.upsert[0].local_key,LABEL)

    def test_ambiguous_alias_is_not_authorized(self):
        draft=StructuredDraft(fields=[*self.draft.fields,field(F+'name','문서 검색ㆍ조회',QUOTES[0],'other')])
        raw=verdict(issue(B,key='문서  검색 · 조회'))
        normalized,allowed,_=self.permissions(raw,draft)
        self.assertFalse(allowed);self.assertFalse(normalized.issues[0].targets)
        self.assertTrue(raw.issues[0].targets)
        self.assertEqual(self.permissions(verdict(issue(B,key=KEY)),draft)[1],{(B,KEY,'upsert')})

    def test_unknown_similar_name_not_guessed(self):
        raw=StructuredPatch(upsert=[field(B,'검색 조건 입력',QUOTES[1],'문서 조회 관리')])
        _,allowed,_=self.permissions(verdict(issue(B,key=KEY)))
        filtered,ignored=filter_semantic_patch(normalize_semantic_row_targets(raw,self.draft,allowed,self.template),allowed)
        self.assertFalse(filtered.upsert);self.assertEqual(len(ignored),1)

    def test_new_row_and_identity_alias_protection(self):
        for key in (KEY,LABEL,'문서 검색  및 조회'):
            self.assertFalse(self.permissions(verdict(issue(F[:-1],key=key)))[1])
        self.assertFalse(self.permissions(verdict(issue(F+'name',key=LABEL)))[1])
        self.assertIn((D+'name','신규','upsert'),self.permissions(verdict(issue(D[:-1],key='신규')))[1])

    def test_invalid_source_index_and_system_id_remain_blocked(self):
        self.assertFalse(self.permissions(verdict(issue(B,key=LABEL,index=999)))[1])
        self.assertFalse(self.permissions(verdict(issue(F+'id',key=LABEL)))[1])

    def test_alias_patch_full_flow_keeps_row_id_and_existing_text(self):
        review=verdict(issue(B,key=LABEL,index=1))
        raw=StructuredPatch(upsert=[field(B,'검색 조건을 입력한다.',QUOTES[1],LABEL)])
        result,calls,events=self.flow(review,raw)
        exported=self.template.export(result.state)['release_scope']['features']
        self.assertTrue(result.source_review_verified); self.assertEqual(len(exported),1)
        self.assertEqual(exported[0]['id'],'FEAT-001');self.assertEqual(exported[0]['name'],LABEL)
        self.assertIn('문서를 검색하고 조회한다.',exported[0]['behavior_and_value'])
        self.assertIn('검색 조건을 입력한다.',exported[0]['behavior_and_value'])
        self.assertEqual(calls[1][1]['repair_targets'],[{'path':B,'local_key':KEY,'action':'upsert'}])
        self.assertTrue(any(e=='structured_semantic_row_keys_normalized' for e,_ in events))
        self.assertTrue(any(e=='structured_semantic_review_targets_normalized' for e,_ in events))
        self.assertEqual(raw.upsert[0].local_key,LABEL)

    def test_typed_patch_with_explicit_fields_survives_alias(self):
        _,schema=typed_contract(self.template.fields,IDENTITIES)
        obj=schema.model_validate({'remove':[{'group':D[:-1],'key':'문서 번호','fields':['source']}],
            'upsert':{'sections':[],'rows':[]}})
        patch=to_patch(obj,self.draft)
        review=verdict(issue(D+'source',key='문서 번호',kind='unsupported',index=2))
        result,calls,_=self.flow(review,patch)
        rows=self.template.export(result.state)['data_rules']['fields']
        self.assertTrue(result.source_review_verified);self.assertIsNone(rows[0]['source'])
        self.assertTrue(rows[0]['required'])
        self.assertIn({'path':D+'source','local_key':'번호','action':'remove'},calls[1][1]['repair_targets'])

    def test_required_clear_only_correction_types(self):
        for kind in ('unsupported','distorted','missing','relation','classification','regression'):
            with self.subTest(kind=kind):
                expected={(D+'required','사유')} if kind in ('unsupported','distorted') else set()
                self.assertEqual(self.clears(verdict(issue(D+'required',key='사유',kind=kind,index=3))),expected)

    def test_required_clear_preserves_condition_and_explicit_false_true(self):
        draft=StructuredDraft(fields=[*self.draft.fields,field(D+'name','알림 수신',QUOTES[6],'알림'),
                                        field(D+'required',False,QUOTES[6],'알림')])
        review=verdict(issue(D+'required',key='사유',kind='distorted',index=3))
        result,calls,_=self.flow(review,StructuredPatch(remove=[StructuredPatchTarget(path=D+'required',local_key='사유')]),draft=draft)
        rows={x['name']:x for x in self.template.export(result.state)['data_rules']['fields']}
        self.assertTrue(result.source_review_verified);self.assertIsNone(rows['삭제 사유']['required'])
        self.assertEqual(rows['삭제 사유']['purpose'],'삭제 시 사유를 필수로 입력한다.')
        self.assertIs(rows['문서 번호']['required'],True);self.assertIs(rows['알림 수신']['required'],False)
        self.assertEqual(len(calls),3)

    def test_required_clear_conflicting_missing_and_unsupported_protected(self):
        review=verdict(issue(D+'required',key='번호',kind='unsupported',index=2),issue(D+'required',key='번호',kind='missing',index=7))
        self.assertFalse(self.clears(review))

    def test_clear_does_not_grant_identity_or_relation_removal(self):
        for path in (D+'name',D+'related_features',F+'included_in_release',B):
            self.assertFalse(self.clears(verdict(issue(path,key='번호',kind='unsupported'))))

    def test_duplicate_format_removal_preserves_policy_and_other_data(self):
        review=verdict(issue(D+'format_and_structure',key='로그',kind='classification',index=4))
        self.assertEqual(self.clears(review),{(D+'format_and_structure','로그')})
        result,calls,_=self.flow(review,StructuredPatch(remove=[StructuredPatchTarget(path=D+'format_and_structure',local_key='로그')]))
        data=self.template.export(result.state)['data_rules']
        self.assertTrue(result.source_review_verified);self.assertEqual(data['storage_and_management'],QUOTES[4])
        self.assertIsNone(next(x for x in data['fields'] if x['name']=='감사 기록')['format_and_structure'])
        self.assertIn({'path':D+'format_and_structure','local_key':'로그','action':'remove'},calls[1][1]['repair_targets'])
        self.assertEqual(len(data['fields']),3)

    def test_format_with_unique_detail_not_implicitly_removable(self):
        for value in (QUOTES[4]+' 기록 번호를 저장한다.', '감사 기록은 2년간 보관한다는 제안만 있다.', '감사 기록은 2년간 보관하지 않는다.'):
            draft=StructuredDraft(fields=[f.model_copy(update={'value':value}) if f.path==D+'format_and_structure' else f for f in self.draft.fields])
            self.assertFalse(self.clears(verdict(issue(D+'format_and_structure',key='로그',kind='classification',index=4)),draft))
        draft=StructuredDraft(fields=[f.model_copy(update={'quotes':[QUOTES[0]]}) if f.path==S else f for f in self.draft.fields])
        self.assertFalse(self.clears(verdict(issue(D+'format_and_structure',key='로그',kind='classification',index=4)),draft))

    def test_format_removal_not_implicitly_allowed_when_storage_changes(self):
        review=verdict(issue(D+'format_and_structure',key='로그',kind='classification',index=4),issue(S,kind='distorted',index=4))
        raw=StructuredPatch(remove=[StructuredPatchTarget(path=D+'format_and_structure',local_key='로그')],
                            upsert=[field(S,QUOTES[4],QUOTES[4])])
        # 원문 정책 동시 변경은 실제 변화가 없어 실패하고 기존 정보가 남는다.
        result,_,_=self.flow(review,raw)
        self.assertTrue(result.review_blocked)
        self.assertEqual(self.template.export(result.state)['data_rules']['fields'][-1]['format_and_structure'],QUOTES[4])

    def test_unauthorized_storage_edit_does_not_block_allowed_clear(self):
        review=verdict(issue(D+'format_and_structure',key='로그',kind='classification',index=4))
        raw=StructuredPatch(remove=[StructuredPatchTarget(path=D+'format_and_structure',local_key='로그')],
                            upsert=[field(S,'잘못된 정책',QUOTES[0])])
        result,_,events=self.flow(review,raw)
        data=self.template.export(result.state)['data_rules']
        self.assertTrue(result.source_review_verified)
        self.assertEqual(data['storage_and_management'],QUOTES[4]);self.assertIsNone(data['fields'][-1]['format_and_structure'])
        self.assertTrue(any(e=='structured_semantic_scope_filtered' for e,_ in events))

    def test_null_format_normalizes_only_if_duplicate_storage_unchanged(self):
        review=verdict(issue(D+'format_and_structure',key='로그',kind='classification',index=4))
        _,allowed,_=self.permissions(review)
        raw=StructuredPatch(upsert=[field(D+'format_and_structure',None,QUOTES[4],'로그')])
        patch,_,cleared=normalize_semantic_nulls(self.draft,raw,allowed,review,self.template,self.count)
        self.assertEqual(cleared,{(D+'format_and_structure','로그')});self.assertFalse(patch.upsert)
        raw.upsert.append(field(S,QUOTES[4],QUOTES[4]))
        self.assertFalse(normalize_semantic_nulls(self.draft,raw,allowed,review,self.template,self.count)[2])

    def test_independent_metadata_clear_survives_bad_same_row_link(self):
        review=verdict(issue(D+'required',key='사유',kind='distorted',index=3),issue(D+'related_features',key='사유',kind='relation',index=3))
        raw=StructuredPatch(remove=[StructuredPatchTarget(path=D+'required',local_key='사유')],
            upsert=[StructuredField(path=D+'related_features',local_key='사유',feature_keys=['없는 기능'],quotes=[QUOTES[3]])])
        remaining=verdict(issue(D+'related_features',key='사유',kind='relation',index=3))
        result,calls,events=self.flow(review,raw,checked=remaining)
        self.assertTrue(result.review_blocked)
        data=self.template.export(result.state)['data_rules']['fields'][1]
        self.assertIsNone(data['required']);self.assertEqual(data['related_features'],[])
        self.assertEqual([c['path'] for c in calls[-1][1]['previous_changes']],[D+'required'])
        self.assertTrue(any(e=='structured_semantic_validation_filtered' for e,_ in events))

    def test_same_issue_same_row_is_atomic(self):
        a=field(D+'purpose','다른 목적',QUOTES[3],'사유');b=field(D+'format_and_structure','잘못된 형식','없는 근거','사유')
        good=field('policies.eligibility_and_permissions','회원만 검색 가능',QUOTES[5])
        coupled=issue(a.path,key='사유',index=3);coupled.targets.append(SemanticTarget(path=b.path,local_key='사유',action='upsert'))
        review=verdict(coupled,issue(good.path,index=5))
        _,allowed,_=self.permissions(review)
        raw=StructuredPatch(upsert=[a,b,good]);_,report=self.inspect(apply_patch(self.draft,raw))
        patch,_,_,deferred=salvage_semantic_patch(self.template,self.base,self.draft,raw,allowed,review,self.source,0,len(TEXT),report)
        self.assertEqual(patch.upsert,[good]);self.assertEqual(deferred,{(a.path,'사유'),(b.path,'사유')})

    def test_identity_change_and_bad_detail_are_atomic(self):
        a=field(D+'name','다른 삭제 사유',QUOTES[3],'사유');b=field(D+'format_and_structure','잘못된 형식','없는 근거','사유')
        good=field('policies.eligibility_and_permissions','회원만 검색 가능',QUOTES[5])
        review=verdict(issue(a.path,key='사유',kind='distorted',index=3),issue(b.path,key='사유',index=3),issue(good.path,index=5))
        _,allowed,_=self.permissions(review)
        raw=StructuredPatch(upsert=[a,b,good]);_,report=self.inspect(apply_patch(self.draft,raw))
        patch,_,_,deferred=salvage_semantic_patch(self.template,self.base,self.draft,raw,allowed,review,self.source,0,len(TEXT),report)
        self.assertEqual(patch.upsert,[good]);self.assertEqual(deferred,{(a.path,'사유'),(b.path,'사유')})

    def test_semantic_regression_still_rolls_back_clear(self):
        review=verdict(issue(D+'required',key='사유',kind='distorted',index=3))
        result,_,_=self.flow(review,StructuredPatch(remove=[StructuredPatchTarget(path=D+'required',local_key='사유')]),
                            checked=verdict(issue(D+'required',key='사유',kind='regression',index=3)))
        self.assertTrue(result.review_blocked)
        self.assertTrue(self.template.export(result.state)['data_rules']['fields'][1]['required'])

    def test_conditional_contract_shared_without_schema_change(self):
        for prompt in (EXTRACT_PROMPT,CORRECT_PROMPT,STRUCTURAL_CORRECT_PROMPT,REVIEW_PROMPT):
            self.assertIn('data_rules.fields.required',prompt);self.assertIn('무조건 필수',prompt)
            self.assertIn('null',prompt);self.assertIn('false',prompt)
        self.assertEqual(self.template.fields[D+'required'],'bool')
        schema,_=typed_contract(self.template.fields,IDENTITIES)
        for value in (True,False,None):
            obj=schema.model_validate({'sections':[],'rows':[{'collection':D[:-1],'key':'사유','facts':[{'field':'required','value':value,'quotes':[QUOTES[3]]}]}]})
            self.assertIs(obj.rows[0].facts[0].value,value)


if __name__=='__main__':unittest.main()
