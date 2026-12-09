"""18.56: exact reference and additive repair safety, including captured 18.55 responses.
No live API calls. Recorded replies are replayed without changing their content.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import IDENTITIES, ProjectState, Template, validate_state
from extraction.semantic_coordinator import review_and_repair
from extraction.semantic_correction import actual_changes, build_correction_plan
from extraction.semantic_references import candidate_aliases
from extraction.semantic_reviewer import REVIEW_SCHEMAS
from extraction.semantic_validator import (
    _feature_claim_ids, _relation_claim_matches, apply_assessments, assessment_errors,
    field_uncertainty_issues, new_change_errors, validate_semantic_correction,
)
from extraction.structured_candidate import inspect_candidate, normalize_correction_feature_references
from extraction.structured_contracts import (
    AccuracyVerdict, IssueAuditVerdict, SemanticIssue, SemanticTarget, StructuredDraft,
    StructuredField, StructuredPatch, StructuredVerdict, issue_id, issue_locations,
)
from questions.required_check import missing_required_proposals
from proposals.proposal_flow import record_source_review, handoff_status

ROOT = Path(__file__).resolve().parents[1]
F = 'release_scope.features.name'
L = 'data_rules.fields.related_features'
N = 'data_rules.fields.name'


def verdict(*issues):
    return StructuredVerdict(valid=not issues, issues=list(issues))


class ActualRequired04Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads((ROOT/'tests/fixtures/claude_required04_replay.json').read_text(encoding='utf-8'))
        cls.text = (ROOT/'examples/ex_01.txt').read_text(encoding='utf-8-sig')
        cls.template = Template(ROOT/'templates/planning-template.json')

    def setUp(self):
        self.assertEqual(hashlib.sha256(self.text.encode()).hexdigest(), self.fixture['source_digest'])
        self.base = ProjectState()
        self.source = Source(self.text)
        self.segments = review_segments(self.text)
        self.candidate, report = inspect_candidate(self.template, self.base,
            StructuredDraft.model_validate(self.fixture['draft']), self.source, 0, len(self.text))
        self.assertFalse(report.issues, report.issues)
        self.draft = report.normalized
        self.accuracy = AccuracyVerdict.model_validate(self.fixture['accuracy'])
        self.audit = IssueAuditVerdict.model_validate(self.fixture['adjudicate'])

    def assessment(self, audit=None, accuracy=None, candidate=None, draft=None):
        a = audit or self.audit
        v = accuracy or self.accuracy
        c = candidate or self.candidate
        d = draft or self.draft
        self.assertFalse(assessment_errors(a, v.issues, self.text, self.template, d, c.state))
        return apply_assessments(a, v, self.template, d, c.state, self.segments)

    def patch(self, name, v, d=None, c=None):
        d, c = d or self.draft, c or self.candidate
        plan = build_correction_plan(v, self.template, len(self.segments), d, c.state, scoped=True)
        return validate_semantic_correction(StructuredPatch.model_validate(self.fixture[name]), template=self.template,
            base=self.base, draft=d, previous_state=c.state, verdict=v, plan=plan, source=self.source,
            start=0, end=len(self.text), segments=self.segments, scoped=True, field_audit_required=True,
            revision=1, trace=None)

    def corrected(self):
        v = self.assessment()
        first = self.patch('first_patch', v)
        self.assertFalse(first.errors, first.errors)
        second = self.patch('second_patch', v, first.draft, first.candidate)
        self.assertFalse(second.errors, second.errors)
        return v, first, second

    def test_recorded_all_twelve_assessments_keep_permissions(self):
        v = self.assessment()
        self.assertEqual(len(v.issues), 12)
        self.assertTrue(all(i.targets for i in v.issues))
        self.assertEqual({issue_id(i) for i in v.issues}, {issue_id(i) for i in self.accuracy.issues})

    def test_recorded_public_id_corrections_keep_all_prior_values(self):
        _, first, second = self.corrected()
        self.assertEqual(len(actual_changes(self.draft, first.draft)), 10)
        self.assertEqual(len(actual_changes(first.draft, second.draft)), 2)
        actual = self.template.export(second.candidate.state)
        expected = copy.deepcopy(self.fixture['saved_json'])
        for field in expected['data_rules']['fields']:
            if field['name'] == '예약 상태':
                field['related_features'] = ['FEAT-003','FEAT-004','FEAT-005','FEAT-006','FEAT-008']
            elif field['name'] == '반납 예정일':
                field['related_features'] = ['FEAT-003','FEAT-009','FEAT-007','FEAT-008']
        self.assertEqual(actual, expected)
        validate_state(self.template, second.candidate.state)
        self.assertEqual(self.base, ProjectState())

    def test_actual_replay_keeps_repairs_and_blocks_uncertain_row(self):
        sequence = [('coverage','coverage'),('accuracy','accuracy'),('adjudicate','adjudicate'),
                    ('correct','first_patch'),('recheck','first_recheck'),('correct','second_patch'),
                    ('recheck','second_recheck'),('coverage','final_coverage'),('accuracy','final_accuracy')]
        remaining = list(sequence)
        events = []
        def reply(phase):
            expected, key = remaining.pop(0)
            self.assertEqual(phase, expected)
            schema = StructuredPatch if phase == 'correct' else REVIEW_SCHEMAS[phase]
            return schema.model_validate(self.fixture[key])
        model = SimpleNamespace(supports_scoped_semantic_review=True, supports_field_semantic_audit=True,
            structured_review=lambda req: reply(req['review_phase']), structured_correct=lambda req: reply('correct'))
        processor = SimpleNamespace(model=model, template=self.template, fields=self.template.fields)
        payload = {'source_text':self.text,'previous_context':'','fields':self.template.fields,
                   'identities':IDENTITIES,'existing':self.template.export(self.base)}
        budget = RecoveryBudget()
        final, issues = review_and_repair(processor, self.base, self.draft, self.candidate, self.source,
            0, len(self.text), payload, budget, lambda s,d: events.append((s,d)))
        self.assertEqual(remaining, [])
        self.assertEqual(budget.remaining, 3)
        self.assertTrue(any('사용자 사번' in i for i in issues))
        self.assertFalse(any('복구 예산을 소진' in i for i in issues))
        self.assertEqual([s for s,d in events].count('structured_initial_semantic_patch'), 2)
        self.assertFalse(any(s in ('structured_semantic_patch_rejected','model_stage_failure') for s,d in events))
        self.assertEqual(self.template.export(final.state), self.template.export(self.corrected()[2].candidate.state))
        # The unresolved review stays unresolved; it must never authorize handoff.
        # The direct repair coordinator returns the issues for the existing graph to persist.
        self.assertTrue(issues)

    def test_actual_later_multirow_review_is_independently_confirmed(self):
        _, _, second = self.corrected()
        accuracy = AccuracyVerdict.model_validate(self.fixture['later_accuracy'])
        audit = IssueAuditVerdict.model_validate(self.fixture['later_adjudicate'])
        checked = self.assessment(audit, accuracy, second.candidate, second.draft)
        self.assertEqual(len(checked.issues), 1)
        self.assertFalse(checked.valid)
        self.assertEqual({t.local_key for t in checked.issues[0].targets}, {'대여 시작일','반납 예정일'})
        plan = build_correction_plan(checked,self.template,len(self.segments),second.draft,second.candidate.state,scoped=True)
        self.assertEqual({k for p,k,a in plan.original_allowed if p == L and a == 'upsert'}, {'대여 시작일','반납 예정일'})

    def test_actual_later_missing_edge_does_not_discard_supported_additions(self):
        v, first, second = self.corrected()
        checked = self.assessment(IssueAuditVerdict.model_validate(self.fixture['later_adjudicate']),
            AccuracyVerdict.model_validate(self.fixture['later_accuracy']), second.candidate, second.draft)
        changes = actual_changes(first.draft, second.draft)
        self.assertFalse(new_change_errors(v,checked,changes,self.template,first.draft,second.draft,
            segments=self.segments,strict=True))
        self.assertFalse(checked.valid)
        self.assertTrue(checked.issues)

    def test_multirow_current_claim_cannot_be_unioned_across_rows(self):
        _, _, second = self.corrected()
        accuracy = AccuracyVerdict.model_validate(self.fixture['later_accuracy'])
        audit = IssueAuditVerdict.model_validate(self.fixture['later_adjudicate'])
        for claim in ('장비 예약 신청, 대여 이력 및 현황 조회',
                      '대여 시작일 related_features: 장비 예약 신청 / 반납 예정일 related_features: FEAT-999',
                      '대여 시작일 related_features: 반납 예정 및 연체 알림 / 반납 예정일 related_features: 장비 예약 신청',
                      '대여 시작일 related_features: 장비 예약 신청 / 대여 시작일 related_features: 장비 예약 신청'):
            with self.subTest(claim=claim):
                changed = audit.model_copy(deep=True)
                changed.assessments[0].current_claim = claim
                checked = self.assessment(changed,accuracy,second.candidate,second.draft)
                self.assertFalse(checked.issues[0].targets)
                self.assertFalse(checked.valid)

    def test_actual_multirow_claim_needs_all_read_locations(self):
        _, _, second = self.corrected()
        accuracy = AccuracyVerdict.model_validate(self.fixture['later_accuracy'])
        audit = IssueAuditVerdict.model_validate(self.fixture['later_adjudicate'])
        audit.assessments[0].locations = audit.assessments[0].locations[:1]
        checked = self.assessment(audit,accuracy,second.candidate,second.draft)
        self.assertFalse(checked.issues[0].targets)

    def test_exact_uncertainty_location_is_read_only(self):
        _, _, second = self.corrected()
        a = AccuracyVerdict.model_validate(self.fixture['final_accuracy'])
        held = field_uncertainty_issues(a,second.draft,self.segments)
        self.assertEqual(len(held),1)
        self.assertFalse(held[0].targets)
        self.assertEqual(issue_locations(held[0])[0].local_key,'사용자 사번')
        plan = build_correction_plan(verdict(*held),self.template,len(self.segments),second.draft,second.candidate.state,scoped=True)
        self.assertFalse(plan.original_allowed)


class ReferenceSafetyTests(unittest.TestCase):
    def setUp(self):
        self.template = Template(ROOT/'templates/planning-template.json')
        self.text = '프로필과 신청 이력을 조회하고 상태를 표시한다.'
        self.source = Source(self.text)
        self.segments = review_segments(self.text)
        self.base = ProjectState()
        self.draft = StructuredDraft(fields=[
            self.field(F,'search','프로필 조회'), self.field(F,'request','신청 처리'), self.field(F,'history','이력 조회'),
            self.field(F,'status','상태 조회'), self.field(N,'first','프로필'),self.field(N,'second','신청 이력'),
            self.field(L,'first',None,('search',)), self.field(L,'second',None,('request',)),
        ])
        self.candidate,self.report = self.inspect(self.draft)
        self.assertFalse(self.report.issues,self.report.issues)
        self.draft = self.report.normalized
        self.feature_ids = {row.label:self.candidate.state.public_ids[rid] for rid,row in self.candidate.state.rows.items() if row.path=='release_scope.features'}

    def field(self,path,key,value=None,refs=()):
        return StructuredField(path=path,local_key=key,value=value,feature_keys=list(refs),quotes=[self.text])

    def inspect(self,draft):
        return inspect_candidate(self.template,self.base,draft,self.source,0,len(self.text))

    def issue(self,key='first',description='관계 누락',kind='relation',action='upsert'):
        return SemanticIssue(kind=kind,description=description,source_indices=[0],
            targets=[SemanticTarget(path=L,local_key=key,action=action)])

    def changed(self,key='first',refs=('search','history')):
        return StructuredDraft(fields=[f.model_copy(update={'feature_keys':list(refs)}) if f.path==L and f.local_key==key else f.model_copy(deep=True) for f in self.draft.fields])

    def test_public_internal_and_local_aliases_resolve_same_identity(self):
        rid = next(rid for rid,row in self.candidate.state.rows.items() if row.label=='이력 조회')
        public = self.feature_ids['이력 조회']
        for key in (rid, public, public.lower()):
            with self.subTest(key=key):
                p = StructuredPatch(upsert=[self.field(L,'first',None,(key,))])
                normalized,bad=normalize_correction_feature_references(p,self.draft,self.candidate.state)
                self.assertFalse(bad)
                self.assertEqual(normalized.upsert[0].feature_keys,['history'])
                self.assertEqual(p.upsert[0].feature_keys,[key])
        aliases=candidate_aliases(self.draft,self.candidate.state)
        self.assertEqual(_feature_claim_ids('history',self.candidate.state,aliases),{public})

    def test_public_id_on_two_carriers_normalizes_and_deduplicates(self):
        rid = next(rid for rid,row in self.candidate.state.rows.items() if row.label=='이력 조회')
        public = self.feature_ids['이력 조회']
        p=StructuredPatch(upsert=[self.field(L,'first',[public,rid],('history',))])
        normalized,bad=normalize_correction_feature_references(p,self.draft,self.candidate.state)
        self.assertFalse(bad)
        self.assertEqual(normalized.upsert[0].value,['history'])
        self.assertEqual(normalized.upsert[0].feature_keys,['history'])

    def test_unknown_public_id_still_rejected(self):
        v=verdict(self.issue())
        plan=build_correction_plan(v,self.template,len(self.segments),self.draft,self.candidate.state,scoped=True)
        p=StructuredPatch(upsert=[self.field(L,'first',None,('FEAT-999',))])
        result=validate_semantic_correction(p,template=self.template,base=self.base,draft=self.draft,
            previous_state=self.candidate.state,verdict=v,plan=plan,source=self.source,start=0,end=len(self.text),
            segments=self.segments,scoped=True,field_audit_required=True,revision=1,trace=None)
        self.assertTrue(result.errors)
        self.assertIsNone(result.candidate)

    def test_public_id_local_key_collision_not_guessed(self):
        public = self.feature_ids['프로필 조회']
        aliases = candidate_aliases(self.draft,self.candidate.state)
        rid = next(rid for rid,row in self.candidate.state.rows.items() if row.label=='이력 조회')
        aliases[('release_scope.features',public)]=rid
        self.assertIsNone(_feature_claim_ids(public,self.candidate.state,aliases))
        d=self.draft.model_copy(deep=True)
        next(f for f in d.fields if f.path==F and f.local_key=='history').local_key=public
        p=StructuredPatch(upsert=[self.field(L,'first',None,(public,))])
        normalized,bad=normalize_correction_feature_references(p,d,self.candidate.state)
        self.assertEqual(bad,{(L,'first')})
        self.assertEqual(normalized.upsert[0].feature_keys,[public])

    def test_explicit_old_absence_is_not_new_regression_but_stays_pending(self):
        after=self.changed()
        pending=self.issue(description='다른 관계 누락. missing_feature_refs: ["status"]')
        checked=verdict(pending)
        errors=new_change_errors(verdict(self.issue()),checked,actual_changes(self.draft,after),self.template,
            self.draft,after,segments=self.segments,strict=True)
        self.assertFalse(errors)
        self.assertFalse(checked.valid)
        self.assertEqual(checked.issues,[pending])

    def test_new_invalid_link_and_unsupported_and_removed_link_rejected(self):
        scenarios=[
            (self.changed(),self.issue(description='새로 추가한 잘못된 관계. missing_feature_refs: ["history"]')),
            (self.changed(),self.issue(description='추가한 값에 근거 없음. missing_feature_refs: ["status"]',kind='unsupported')),
            (self.changed(refs=('history',)),self.issue(description='기존 관계 누락. missing_feature_refs: ["status"]')),
            (self.changed(),self.issue(description='불명확한 관계 누락')),
            (self.changed(),self.issue(description='없는 기능. missing_feature_refs: ["not-a-real-feature"]')),
        ]
        for after,issue in scenarios:
            with self.subTest(issue=issue.description):
                errors=new_change_errors(verdict(self.issue()),verdict(issue),actual_changes(self.draft,after),
                    self.template,self.draft,after,segments=self.segments,strict=True)
                self.assertTrue(errors)

    def test_held_uncertainty_of_changed_field_still_blocks(self):
        after=self.changed()
        issue=self.issue(description='추가한 연결의 근거 불확실',kind='classification')
        issue._held_targets=tuple(issue.targets)
        issue.targets=[]
        errors=new_change_errors(verdict(self.issue()),verdict(issue),actual_changes(self.draft,after),self.template,
            self.draft,after,segments=self.segments,strict=True)
        self.assertTrue(errors)
        self.assertFalse(issue.targets)

    def test_held_uncertainty_of_untouched_field_does_not_discard_repair(self):
        after=self.changed()
        issue=self.issue(key='second',description='기존 연결의 근거 불확실',kind='classification')
        issue._held_targets=tuple(issue.targets)
        issue.targets=[]
        checked=verdict(issue)
        errors=new_change_errors(verdict(self.issue()),checked,actual_changes(self.draft,after),self.template,
            self.draft,after,segments=self.segments,strict=True)
        self.assertFalse(errors)
        self.assertFalse(checked.valid)
        self.assertFalse(issue.targets)


if __name__ == '__main__':
    unittest.main()
