"""누락 보완 시 기존 값과 근거를 보존하는 회귀 검사(외부 API 호출 없음)."""
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import ProjectState, Template, validate_state
from extraction.structured_initial import (
    StructuredDraft, StructuredField, StructuredPatch, StructuredPatchTarget,
    StructuredVerdict, SemanticIssue, SemanticTarget, apply_patch, ingest_initial,
    inspect_candidate, inspect_semantic_patch, preserve_missing_values, semantic_permissions,
)

TEMPLATE = Path(__file__).resolve().parents[1] / 'templates' / 'planning-template.json'
POLICY = 'policies.behavior_and_state_changes'
FEATURE = 'release_scope.features.behavior_and_value'
FEATURE_NAME = 'release_scope.features.name'
CHECKS = 'release_scope.features.done_criteria'


def field(path, value, quote, key=None, mode='set'):
    return StructuredField(path=path, local_key=key, value=value,
                           mode=mode, quotes=[quote] if quote else [])


def issue(path, key=None, kind='missing', index=0, action='upsert'):
    return SemanticIssue(kind=kind, description='원문과 비교하여 확인한 문제', source_indices=[index],
                         targets=[SemanticTarget(path=path, local_key=key, action=action)])


def verdict(*issues):
    return StructuredVerdict(valid=not issues, issues=list(issues))


class MissingMergeTests(unittest.TestCase):
    def setUp(self):
        self.template = Template(TEMPLATE)
        self.old = field(POLICY, '승인 대기 상태를 저장한다.', '승인 대기 상태를 저장한다.')
        self.add = field(POLICY, '거절 상태를 저장한다.', '거절 상태를 저장한다.')
        self.draft = StructuredDraft(fields=[self.old])
        self.source = Source(self.old.value + ' ' + self.add.value)
        self.missing = verdict(issue(POLICY))

    def merge(self, draft, patch, review):
        return preserve_missing_values(draft, patch, review, self.template,
                                       len(review_segments(self.source.text)))

    def test_missing_text_keeps_existing_value_and_evidence(self):
        patch = StructuredPatch(upsert=[self.add])
        updated = apply_patch(self.draft, self.merge(self.draft, patch, self.missing))
        self.assertEqual(updated.fields[0].value, self.old.value + '\n' + self.add.value)
        self.assertEqual(updated.fields[0].quotes, [*self.old.quotes, *self.add.quotes])
        self.assertEqual(self.draft.fields, [self.old])
        self.assertEqual(patch.upsert, [self.add])
        candidate, report = inspect_candidate(self.template, ProjectState(), updated, self.source,
                                             0, len(self.source.text))
        self.assertEqual(report.issues, [])
        self.assertEqual(candidate.state.cells[POLICY].value, updated.fields[0].value)
        self.assertEqual(len(candidate.state.cells[POLICY].evidence), 2)

    def test_missing_list_keeps_order_and_removes_duplicates(self):
        old = field(CHECKS, ['승인 상태 저장', '권한 확인'], self.old.value, 'review')
        added = field(CHECKS, ['권한 확인', '거절 상태 저장'], self.add.value, 'review')
        draft = StructuredDraft(fields=[old])
        merged = self.merge(draft, StructuredPatch(upsert=[added]), verdict(issue(CHECKS, 'review')))
        self.assertEqual(merged.upsert[0].value, ['승인 상태 저장', '권한 확인', '거절 상태 저장'])
        self.assertEqual(merged.upsert[0].quotes, [*old.quotes, *added.quotes])

    def test_explicit_distortion_is_replaced_not_appended(self):
        patch = StructuredPatch(upsert=[self.add])
        merged = self.merge(self.draft, patch, verdict(issue(POLICY, kind='distorted')))
        self.assertEqual(merged, patch)
        self.assertEqual(apply_patch(self.draft, merged).fields[0].value, self.add.value)

    def test_missing_and_distortion_same_target_can_replace(self):
        patch = StructuredPatch(upsert=[self.add])
        merged = self.merge(self.draft, patch, verdict(issue(POLICY), issue(POLICY, kind='distorted')))
        self.assertEqual(merged, patch)

    def test_full_value_already_returned_is_not_duplicated(self):
        whole = self.add.model_copy(update={'value': self.old.value + '\n' + self.add.value})
        merged = self.merge(self.draft, StructuredPatch(upsert=[whole]), self.missing)
        self.assertEqual(merged.upsert[0].value, whole.value)
        self.assertEqual(merged.upsert[0].quotes, [*self.old.quotes, *self.add.quotes])

    def test_existing_mode_preserved_and_repeat_fragment_not_duplicated(self):
        old = self.old.model_copy(update={'mode': 'append'})
        draft = StructuredDraft(fields=[old])
        patch = StructuredPatch(upsert=[self.add])
        updated = apply_patch(draft, self.merge(draft, patch, self.missing))
        self.assertEqual(updated.fields[0].mode, 'append')
        twice = apply_patch(updated, self.merge(updated, patch, self.missing))
        self.assertEqual(twice, updated)

    def test_missing_new_row_and_single_value_are_not_concatenated(self):
        identity = field('data_rules.fields.name', '신청자 사번', self.add.value, 'staff')
        priority = field('release_scope.features.priority', 'P0', self.old.value, 'review')
        new_priority = priority.model_copy(update={'value': 'P1'})
        patch = StructuredPatch(upsert=[identity, new_priority])
        merged = self.merge(StructuredDraft(fields=[priority]), patch,
                            verdict(issue(identity.path, 'staff'), issue(priority.path, 'review')))
        self.assertEqual(merged, patch)

    def test_missing_new_evidence_is_not_hidden_by_old_evidence(self):
        bad = self.add.model_copy(update={'quotes': []})
        merged = self.merge(self.draft, StructuredPatch(upsert=[bad]), self.missing)
        candidate = apply_patch(self.draft, merged)
        _, report = inspect_candidate(self.template, ProjectState(), candidate, self.source, 0, len(self.source.text))
        self.assertTrue(any('missing_evidence' in e for e in report.issues))

    def test_invalid_quote_still_rejected(self):
        bad = self.add.model_copy(update={'quotes': ['원문에 없는 인용']})
        merged = self.merge(self.draft, StructuredPatch(upsert=[bad]), self.missing)
        _, report = inspect_candidate(self.template, ProjectState(), apply_patch(self.draft, merged),
                                      self.source, 0, len(self.source.text))
        self.assertTrue(any('invalid_quote' in e for e in report.issues))

    def test_scope_and_structure_patch_behavior_unchanged(self):
        extra = field('overview.summary', '임의 수정', self.add.value)
        raw = StructuredPatch(upsert=[self.add, extra])
        allowed, _ = semantic_permissions(self.missing, self.template, 2)
        self.assertIn('semantic_repair_scope_violation', inspect_semantic_patch(
            self.draft, self.merge(self.draft, raw, self.missing), allowed)[0])
        # 공통 apply_patch는 구조 교정에서도 사용하므로 기존 교체 동작을 유지한다.
        self.assertEqual(apply_patch(self.draft, StructuredPatch(upsert=[self.add])).fields, [self.add])

    def test_invalid_type_and_explicit_remove_unchanged(self):
        bad = self.add.model_copy(update={'value': True})
        merged = self.merge(self.draft, StructuredPatch(upsert=[bad]), self.missing)
        _, report = inspect_candidate(self.template, ProjectState(), apply_patch(self.draft, merged),
                                      self.source, 0, len(self.source.text))
        self.assertTrue(any('wrong_value_type' in e for e in report.issues))
        remove = StructuredPatch(remove=[StructuredPatchTarget(path=POLICY)])
        self.assertEqual(self.merge(self.draft, remove, verdict(issue(POLICY, kind='unsupported', action='remove'))), remove)

    def test_full_flow_preserves_two_fields_and_adds_new_row(self):
        source = ('신청 승인 기능을 제공한다. 관리자만 승인할 수 있다. 승인 대기 상태를 저장한다. '
                  '거절 시 거절 상태를 저장한다. 신청자 사번을 기록한다.')
        behavior = field(FEATURE, '관리자만 승인할 수 있다.', '관리자만 승인할 수 있다.', 'review')
        name = field(FEATURE_NAME, '신청 승인', '신청 승인 기능을 제공한다.', 'review')
        draft = StructuredDraft(fields=[name, behavior, self.old])
        add = field(POLICY, '거절 상태를 저장한다.', '거절 시 거절 상태를 저장한다.')
        add_feature = field(FEATURE, '거절 상태를 저장한다.', '거절 시 거절 상태를 저장한다.', 'review')
        data = field('data_rules.fields.name', '신청자 사번', '신청자 사번을 기록한다.', 'staff')
        reviews = iter([verdict(issue(POLICY), issue(FEATURE, 'review'), issue(data.path, 'staff')), verdict()])
        requests = []
        def review(payload):
            requests.append(payload)
            return next(reviews)
        model = SimpleNamespace(structured_extract=lambda _: draft, structured_review=review,
                                structured_correct=lambda _: StructuredPatch(upsert=[add, add_feature, data]))
        processor = SimpleNamespace(model=model, template=self.template, fields=self.template.fields)
        result = ingest_initial(processor, ProjectState(), source, 'test.txt', budget=RecoveryBudget(4))
        self.assertTrue(result.source_review_verified)
        self.assertFalse(result.review_blocked)
        validate_state(self.template, result.state)
        doc = self.template.export(result.state)
        self.assertEqual(doc['policies']['behavior_and_state_changes'], self.old.value + '\n' + add.value)
        self.assertEqual(doc['release_scope']['features'][0]['behavior_and_value'], behavior.value + '\n' + add_feature.value)
        self.assertEqual(doc['data_rules']['fields'][0]['name'], '신청자 사번')
        self.assertEqual(len(requests), 2)
        # 재검토에는 실제 병합된 후보가 전달된다.
        self.assertEqual(requests[1]['candidate_json'], doc)
        changed = {c['path']: c for c in requests[1]['previous_changes']}
        self.assertIn(behavior.value, changed[FEATURE]['after']['value'])


if __name__ == '__main__':
    unittest.main()
