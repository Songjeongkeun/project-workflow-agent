"""신규 반복 행의 의미 교정 범위 정규화 및 기존 데이터 보호 검사."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import IDENTITIES, SYSTEM_OWNED_PATHS, ProjectState, Template, Row, validate_state
from extraction.structured_initial import (StructuredDraft, StructuredField, StructuredPatch,
    StructuredPatchTarget, SemanticIssue, SemanticTarget, StructuredVerdict,
    semantic_permissions, filter_semantic_patch, ingest_initial)

DATA = 'data_rules.fields'
NAME = DATA + '.name'
PURPOSE = DATA + '.purpose'
SUMMARY = 'overview.summary'
TEXT = '도서 신청 서비스를 제공한다. 신청자 이름을 저장한다. 연락처를 신청 확인에 사용한다.'


def field(path, key, value, quote=None):
    return StructuredField(path=path, local_key=key, value=value, quotes=[quote or value])


def verdict(path=DATA, key='연락처', kind='missing', action='upsert', indices=(2,)):
    return StructuredVerdict(valid=False, issues=[SemanticIssue(kind=kind, description='누락 확인',
        source_indices=list(indices), targets=[SemanticTarget(path=path, local_key=key, action=action)])])


class NewRowScopeTests(unittest.TestCase):
    def setUp(self):
        self.template = Template(Path(__file__).resolve().parents[1]/'templates'/'planning-template.json')
        self.summary = field(SUMMARY, None, '도서 신청 서비스를 제공한다.')
        self.old = field(NAME, '기존', '신청자 이름', '신청자 이름을 저장한다.')
        self.draft = StructuredDraft(fields=[self.summary, self.old])
        self.new = field(NAME, '연락처', '연락처', '연락처를 신청 확인에 사용한다.')
        self.purpose = field(PURPOSE, '연락처', '신청 확인', '연락처를 신청 확인에 사용한다.')

    def scope(self, review, state=None):
        return semantic_permissions(review, self.template, 3, draft=self.draft, existing_state=state)

    def test_all_template_collections_expand_only_editable_fields(self):
        for group, identity_field in IDENTITIES.items():
            with self.subTest(group=group):
                allowed,warnings = self.scope(verdict(path=group))
                self.assertFalse(warnings)
                self.assertEqual(allowed,{(p,'연락처','upsert') for p in self.template.fields
                                         if p.rpartition('.')[0]==group and p not in SYSTEM_OWNED_PATHS})
                self.assertIn((group+'.'+identity_field,'연락처','upsert'),allowed)

    def test_explicit_leaf_still_exact(self):
        self.assertEqual(self.scope(verdict(path=NAME,key='기존')),
                         ({(NAME,'기존','upsert')},[]))

    def test_existing_draft_key_and_whitespace_alias_blocked(self):
        for key in ('기존','기 존'):
            self.assertFalse(self.scope(verdict(key=key))[0])

    def test_existing_state_label_and_row_id_blocked(self):
        state=ProjectState(rows={'R0001':Row(path=DATA,label='신청자 이름')})
        for key in ('R0001','신청자 이름','신청자이름'):
            self.assertFalse(self.scope(verdict(key=key),state)[0])

    def test_collection_remove_distortion_unknown_and_missing_evidence_blocked(self):
        for review in (verdict(action='remove'),verdict(kind='distorted'),verdict(kind='classification'),
                       verdict(path='data_rules.unknown'),verdict(key=None),verdict(key=' '),
                       verdict(indices=()),verdict(indices=(3,)),verdict(indices=(-1,))):
            with self.subTest(review=review):
                allowed,warnings=self.scope(review)
                self.assertFalse(allowed);self.assertTrue(warnings)

    def test_without_draft_does_not_grant_new_scope(self):
        self.assertFalse(semantic_permissions(verdict(),self.template,3)[0])

    def test_only_target_row_and_upserts_survive(self):
        allowed,_=self.scope(verdict())
        extra=field(NAME,'다른 행','다른 값')
        patch=StructuredPatch(upsert=[self.new,self.purpose,extra,self.old],
                              remove=[StructuredPatchTarget(path=NAME,local_key='기존')])
        filtered,ignored=filter_semantic_patch(patch,allowed)
        self.assertEqual(filtered.upsert,[self.new,self.purpose]);self.assertFalse(filtered.remove)
        self.assertEqual(len(ignored),3)

    def test_conflicting_explicit_action_stays_blocked(self):
        review=verdict()
        review.issues.extend(verdict(path=NAME,action='remove',kind='unsupported').issues)
        allowed,warnings=self.scope(review)
        self.assertNotIn((NAME,'연락처','upsert'),allowed)
        self.assertNotIn((NAME,'연락처','remove'),allowed)
        self.assertTrue(warnings)

    def run_flow(self, patch, draft=None):
        calls=[]; events=[]
        reviews=iter([verdict(),StructuredVerdict(valid=True,issues=[])])
        def review(payload):
            calls.append(('review',payload));return next(reviews)
        def correct(payload):
            calls.append(('correct',payload));return patch
        model=SimpleNamespace(structured_extract=lambda _:draft or self.draft,
                              structured_review=review,structured_correct=correct)
        processor=SimpleNamespace(model=model,template=self.template,fields=self.template.fields)
        result=ingest_initial(processor,ProjectState(),TEXT,'example.txt',budget=RecoveryBudget(4),
                              trace=lambda e,d:events.append((e,d)))
        validate_state(self.template,result.state)
        return result,calls,events

    def test_flow_creates_row_and_preserves_old_state(self):
        result,calls,_=self.run_flow(StructuredPatch(upsert=[self.new,self.purpose,
                                         field(SUMMARY,None,'허위 요약')]))
        self.assertTrue(result.source_review_verified)
        self.assertEqual([x[0] for x in calls],['review','correct','review'])
        rows=self.template.export(result.state)['data_rules']['fields']
        self.assertEqual([r['name'] for r in rows],['신청자 이름','연락처'])
        self.assertEqual(rows[1]['purpose'],'신청 확인')
        self.assertIsNone(rows[1]['required'])
        self.assertEqual(result.state.cells[SUMMARY].value,self.summary.value)
        self.assertEqual({c['path'] for c in calls[-1][1]['previous_changes']},{NAME,PURPOSE})

    def test_flow_alias_cannot_overwrite_existing_row(self):
        alias=field(NAME,'연락처','신청자 이름','신청자 이름을 저장한다.')
        result,calls,_=self.run_flow(StructuredPatch(upsert=[alias,self.purpose]))
        self.assertTrue(result.review_blocked)
        self.assertEqual(len(self.template.export(result.state)['data_rules']['fields']),1)
        self.assertEqual([x[0] for x in calls],['review','correct','correct'])

    def test_flow_missing_identity_still_rejected(self):
        result,_,_=self.run_flow(StructuredPatch(upsert=[self.purpose]))
        self.assertTrue(result.review_blocked)
        self.assertEqual(len(self.template.export(result.state)['data_rules']['fields']),1)

    def test_flow_bad_quote_still_rejected(self):
        bad=self.new.model_copy(update={'quotes':['원문에 없는 인용']})
        result,_,_=self.run_flow(StructuredPatch(upsert=[bad,self.purpose]))
        self.assertTrue(result.review_blocked)
        self.assertEqual(len(self.template.export(result.state)['data_rules']['fields']),1)

    def test_flow_invalid_boolean_still_rejected(self):
        bad=field(DATA+'.required','연락처','yes','연락처를 신청 확인에 사용한다.')
        result,_,_=self.run_flow(StructuredPatch(upsert=[self.new,bad]))
        self.assertTrue(result.review_blocked)
        self.assertEqual(len(self.template.export(result.state)['data_rules']['fields']),1)

if __name__=='__main__':unittest.main()
