"""의미 교정 시 검토자가 지정한 경로·행·작업만 변경한다."""
import unittest
from pathlib import Path
from core.planning_schema import Template
from extraction.structured_initial import (StructuredDraft, StructuredField, StructuredPatch,
    StructuredPatchTarget, SemanticTarget, SemanticIssue, StructuredVerdict,
    inspect_semantic_patch, semantic_permissions)


class SemanticRepairScopeTests(unittest.TestCase):
    """기존 분류 정정 시나리오의 보호 조건을 새 교정 계약으로 검증한다."""

    def setUp(self):
        self.template = Template(Path(__file__).resolve().parents[1] / 'templates' / 'planning-template.json')
        self.draft = StructuredDraft(fields=[
            StructuredField(path='data_rules.fields.name', local_key='예약 정보 삭제 시점', value='예약 정보 삭제 시점'),
            StructuredField(path='data_rules.fields.purpose', local_key='예약 정보 삭제 시점', value='예약 삭제 시점 기록'),
            StructuredField(path='data_rules.fields.source', local_key='예약 정보 삭제 시점', value='예약 시스템'),
            StructuredField(path='data_rules.fields.related_features', local_key='예약 정보 삭제 시점', feature_keys=['곡 신청']),
            StructuredField(path='data_rules.fields.name', local_key='예약 번호', value='예약 번호'),
            StructuredField(path='release_scope.features.name', local_key='예약 정보 삭제 시점', value='동명 기능'),
        ])
        self.removals = [SemanticTarget(path=p, local_key='예약 정보 삭제 시점', action='remove')
                         for p in ('data_rules.fields.name', 'data_rules.fields.purpose',
                                   'data_rules.fields.source', 'data_rules.fields.related_features')]
        self.issue = SemanticIssue(kind='classification', description='보관 정책을 데이터 행으로 잘못 분류했어.',
            source_indices=[0], targets=[*self.removals,
                SemanticTarget(path='data_rules.storage_and_management', action='upsert'),
                SemanticTarget(path='release_scope.supported_platforms', action='upsert')])
        self.allowed, self.warnings = semantic_permissions(StructuredVerdict(valid=False, issues=[self.issue]), self.template, 1)

    def test_reported_remove_is_accepted(self):
        patch = StructuredPatch(remove=[StructuredPatchTarget(path=t.path, local_key=t.local_key) for t in self.removals])
        self.assertEqual(inspect_semantic_patch(self.draft, patch, self.allowed), [])

    def test_other_row_is_rejected(self):
        patch = StructuredPatch(remove=[StructuredPatchTarget(path='data_rules.fields.name', local_key='예약 번호')])
        self.assertIn('semantic_repair_scope_violation', inspect_semantic_patch(self.draft, patch, self.allowed)[0])

    def test_other_section_same_name_is_rejected(self):
        patch = StructuredPatch(remove=[StructuredPatchTarget(path='release_scope.features.name', local_key='예약 정보 삭제 시점')])
        self.assertIn('semantic_repair_scope_violation', inspect_semantic_patch(self.draft, patch, self.allowed)[0])

    def test_nonexistent_row_is_rejected(self):
        patch = StructuredPatch(remove=[StructuredPatchTarget(path='data_rules.fields.name', local_key='없는 행')])
        allowed = {('data_rules.fields.name', '없는 행', 'remove')}
        self.assertIn('invalid_patch', inspect_semantic_patch(self.draft, patch, allowed)[0])

    def test_regular_review_path_is_still_allowed(self):
        patch = StructuredPatch(upsert=[StructuredField(path='release_scope.supported_platforms', value=['웹'])])
        self.assertEqual(inspect_semantic_patch(self.draft, patch, self.allowed), [])

    def test_no_named_row_means_no_row_permission(self):
        issue = self.issue.model_copy(update={'targets': [SemanticTarget(path='data_rules.fields.name', action='remove')]})
        allowed, warnings = semantic_permissions(StructuredVerdict(valid=False, issues=[issue]), self.template, 1)
        self.assertEqual(allowed, set())
        self.assertTrue(warnings)

    def test_no_reviewed_section_means_no_row_permission(self):
        issue = self.issue.model_copy(update={'targets': [SemanticTarget(path='goals.expected_change', action='upsert')]})
        allowed, _ = semantic_permissions(StructuredVerdict(valid=False, issues=[issue]), self.template, 1)
        self.assertEqual(allowed, {('goals.expected_change', None, 'upsert')})
        patch = StructuredPatch(remove=[StructuredPatchTarget(path='data_rules.fields.name', local_key='예약 정보 삭제 시점')])
        self.assertTrue(inspect_semantic_patch(self.draft, patch, allowed))


if __name__ == '__main__':
    unittest.main()
