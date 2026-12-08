"""구조 복구 회귀 검사. 실제 API 호출 없이 원문, 후보, 교정안을 대조한다.

운영 코드에 특정 프로젝트나 테스트 전용 분기를 추가하지 않는다.
LangGraph 통합 검사는 실제 의존성이 설치된 환경에서 실행한다.
"""
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.object_contract import model_payload, ObjectPatch, to_patch
from core.planning_logic import Source, locate
from core.planning_schema import (IDENTITIES, FEATURE_LINK_PATHS, SYSTEM_OWNED_PATHS,
                                  ProjectState, Template, validate_state)
from extraction.structured_initial import (
    StructuredDraft, StructuredField, StructuredPatch, StructuredPatchTarget,
    StructuredVerdict, apply_patch, apply_structural_patch, inspect_candidate,
    inspect_structural_repair, structural_draft_signature, structural_quote_hints,
)

TEMPLATE = Path(__file__).resolve().parents[1] / 'templates' / 'planning-template.json'


def field(path, value=None, quote=None, *, key=None, quotes=None, refs=None, mode='set'):
    return StructuredField(path=path, local_key=key, value=value, mode=mode,
                           quotes=quotes if quotes is not None else ([quote] if quote is not None else []),
                           feature_keys=refs or [])


def target(item):
    return StructuredPatchTarget(path=item.path, local_key=item.local_key)


class StructuralRepairTests(unittest.TestCase):
    def setUp(self):
        self.template = Template(TEMPLATE)
        self.base = ProjectState()
        self.text = '도서 검색 기능을 제공한다. 대출 기간은 14일이다. 연체 중에는 대출을 차단한다.'
        self.source = Source(self.text)
        self.good = field('overview.summary', '도서 검색 서비스', '도서 검색 기능을 제공한다.')
        self.bad = field('data_rules.storage_and_management', '대출 기간 14일', '대출 기간은 41일이다.')
        self.fixed = self.bad.model_copy(update={'quotes': ['대출 기간은 14일이다.']})
        self.draft = StructuredDraft(fields=[self.good, self.bad])

    def inspect(self, draft, source=None, base=None):
        source = source or self.source
        return inspect_candidate(self.template, base or self.base, draft, source, 0, len(source.text))

    def repair(self, draft, patch, source=None, base=None, seen=()):
        source = source or self.source
        base = base or self.base
        _, report = self.inspect(draft, source, base)
        return inspect_structural_repair(self.template, base, draft, patch, report,
                                         source, 0, len(source.text), seen=seen)

    def test_existing_remove_and_upsert_becomes_one_replacement(self):
        before = self.draft.model_copy(deep=True)
        patch = StructuredPatch(remove=[target(self.bad)], upsert=[self.fixed])
        patch_before = patch.model_copy(deep=True)
        updated, report, errors = self.repair(self.draft, patch)
        self.assertEqual(errors, [])
        self.assertEqual(report.issues, [])
        self.assertEqual(updated.fields, [self.good, self.fixed])
        self.assertEqual(self.draft, before)
        self.assertEqual(patch, patch_before)
        self.assertEqual(self.base, ProjectState())

    def test_general_patch_contract_did_not_change(self):
        patch = StructuredPatch(remove=[target(self.bad)], upsert=[self.fixed])
        with self.assertRaisesRegex(ValueError, '동시에'):
            apply_patch(self.draft, patch)

    def test_duplicate_raw_fields_are_replaced_only_at_target(self):
        other = self.good.model_copy(deep=True)
        conflicting = self.bad.model_copy(update={'value': '대출 기간 41일'})
        draft = StructuredDraft(fields=[self.good, self.bad, conflicting, other])
        patch = StructuredPatch(remove=[target(self.bad)], upsert=[self.fixed])
        updated = apply_structural_patch(draft, patch, {(self.bad.path, None)})
        self.assertEqual(updated.fields, [self.good, self.fixed, other])

    def test_overlap_does_not_bypass_scope(self):
        patch = StructuredPatch(remove=[target(self.good)], upsert=[self.good])
        _, _, errors = self.repair(self.draft, patch)
        self.assertIn('structural_repair_scope_violation', errors[0])

    def test_healthy_sibling_removal_is_rejected(self):
        patch = StructuredPatch(remove=[target(self.good)], upsert=[self.fixed])
        _, _, errors = self.repair(self.draft, patch)
        self.assertIn('structural_repair_scope_violation', errors[0])
        self.assertEqual(self.draft.fields, [self.good, self.bad])

    def test_absent_overlap_is_not_silently_accepted(self):
        missing = field('overview.project_name', '도서', '도서 검색 기능을 제공한다.')
        patch = StructuredPatch(remove=[target(missing)], upsert=[missing])
        with self.assertRaises(ValueError):
            apply_structural_patch(self.draft, patch, {(missing.path, None)})

    def test_empty_replacement_is_rejected(self):
        patch = StructuredPatch(remove=[target(self.bad)],
                                upsert=[self.bad.model_copy(update={'value': None})])
        _, _, errors = self.repair(self.draft, patch)
        self.assertIn('explicit_removal_required', errors[0])

    def test_conflicting_updates_are_rejected(self):
        different = self.fixed.model_copy(update={'value': '대출 기간 7일'})
        patch = StructuredPatch(remove=[target(self.bad)], upsert=[self.fixed, different])
        _, _, errors = self.repair(self.draft, patch)
        self.assertIn('conflicting_patch_updates', errors[0])

    def test_explicit_removal_of_invalid_field_is_still_allowed(self):
        updated, report, errors = self.repair(self.draft, StructuredPatch(remove=[target(self.bad)]))
        self.assertEqual(errors, [])
        self.assertEqual(report.issues, [])
        self.assertEqual(updated.fields, [self.good])
        # 구조 검사 성공은 삭제된 사실의 의미 보존을 보장하지 않는다. 의미 검토는 이후 별도 수행한다.

    def test_empty_patch_is_rejected(self):
        _, _, errors = self.repair(self.draft, StructuredPatch())
        self.assertIn('empty_structural_patch', errors[0])

    def test_identical_wrong_quote_is_no_effect(self):
        _, _, errors = self.repair(self.draft, StructuredPatch(upsert=[self.bad]))
        self.assertEqual(errors[0], 'structural_repair_no_effect')
        self.assertTrue(any('invalid_quote' in e for e in errors))

    def test_different_wrong_quote_is_not_progress(self):
        changed = self.bad.model_copy(update={'quotes': ['대출 기간은 10일이다.']})
        _, _, errors = self.repair(self.draft, StructuredPatch(upsert=[changed]))
        self.assertEqual(errors[0], 'structural_repair_no_progress')

    def test_partial_quote_repair_counts_as_progress(self):
        bad = self.bad.model_copy(update={'quotes': ['대출 기간은 41일이다.', '대출 기간은 10일이다.']})
        partial = bad.model_copy(update={'quotes': ['대출 기간은 14일이다.', '대출 기간은 10일이다.']})
        draft = StructuredDraft(fields=[self.good, bad])
        updated, report, errors = self.repair(draft, StructuredPatch(upsert=[partial]))
        self.assertEqual(errors, [])
        self.assertTrue(report.issues)
        updated, report, errors = self.repair(updated, StructuredPatch(upsert=[self.fixed]))
        self.assertEqual(errors, [])
        self.assertEqual(report.issues, [])

    def test_seen_draft_cycle_is_rejected_even_if_field_order_changes(self):
        seen = {structural_draft_signature(StructuredDraft(fields=[self.fixed, self.good]))}
        _, _, errors = self.repair(self.draft, StructuredPatch(upsert=[self.fixed]), seen=seen)
        self.assertEqual(errors[0], 'structural_repair_cycle')

    def test_wrong_type_correction_preserves_real_boolean(self):
        source = Source('회의실 예약 기능은 출시한다.')
        name = field('release_scope.features.name', '회의실 예약', '회의실 예약 기능', key='room')
        bad = field('release_scope.features.included_in_release', 'true', source.text, key='room')
        good = bad.model_copy(update={'value': True})
        draft = StructuredDraft(fields=[name, bad])
        updated, report, errors = self.repair(draft, StructuredPatch(upsert=[good]), source)
        self.assertEqual(errors, [])
        trial, report = self.inspect(updated, source)
        self.assertEqual(report.issues, [])
        self.assertIs(self.template.export(trial.state)['release_scope']['features'][0]['included_in_release'], True)

    def test_missing_identity_can_be_created_without_rewriting_sibling(self):
        source = Source('재고 조정 시 담당자 사번을 기록한다.')
        purpose = field('data_rules.fields.purpose', '재고 조정 담당자 기록', source.text, key='staff')
        name = field('data_rules.fields.name', '담당자 사번', '담당자 사번', key='staff')
        draft = StructuredDraft(fields=[purpose])
        updated, report, errors = self.repair(draft, StructuredPatch(upsert=[name]), source)
        self.assertEqual(errors, [])
        self.assertEqual(report.issues, [])
        self.assertIn(purpose, updated.fields)
        trial, _ = self.inspect(updated, source)
        exported = self.template.export(trial.state)['data_rules']['fields'][0]
        self.assertEqual(exported['name'], '담당자 사번')
        self.assertEqual(exported['purpose'], '재고 조정 담당자 기록')

    def test_invalid_identity_quote_and_missing_identity_cleared_together(self):
        source = Source('승인된 신청을 다시 승인하려 하면 기존 상태를 안내한다.')
        condition = field('policies.exceptions.condition', '중복 승인', '승인된 신청을 다시 승인하려 해도', key='repeat')
        response = field('policies.exceptions.system_response', '기존 상태 안내', '기존 상태를 안내한다.', key='repeat')
        fixed = condition.model_copy(update={'quotes': ['승인된 신청을 다시 승인하려 하면']})
        draft = StructuredDraft(fields=[condition, response])
        _, before = self.inspect(draft, source)
        self.assertTrue(any('invalid_quote' in e for e in before.issues))
        self.assertTrue(any('missing_identity_field' in e for e in before.issues))
        updated, after, errors = self.repair(draft, StructuredPatch(upsert=[fixed]), source)
        self.assertEqual(errors, [])
        self.assertEqual(after.issues, [])
        self.assertIn(response, updated.fields)
        trial, _ = self.inspect(updated, source)
        validate_state(self.template, trial.state)
        for cell in trial.state.cells.values():
            for evidence in cell.evidence:
                self.assertEqual(source.text[evidence.start:evidence.end], evidence.quote)

    def test_unknown_related_feature_key_is_corrected_and_public_id_valid(self):
        source = Source('현장 점검 기능에서 사진을 저장한다.')
        feature = field('release_scope.features.name', '현장 점검', '현장 점검 기능', key='inspection')
        data = field('data_rules.fields.name', '사진', '사진을 저장한다.', key='photo')
        relation = field('data_rules.fields.related_features', ['wrong'], source.text, key='photo')
        fixed = relation.model_copy(update={'value': ['inspection']})
        draft = StructuredDraft(fields=[feature, data, relation])
        updated, after, errors = self.repair(draft, StructuredPatch(upsert=[fixed]), source)
        self.assertEqual(errors, [])
        self.assertEqual(after.issues, [])
        trial, _ = self.inspect(updated, source)
        doc = self.template.export(trial.state)
        self.assertEqual(doc['data_rules']['fields'][0]['related_features'], [doc['release_scope']['features'][0]['id']])
        validate_state(self.template, trial.state)

    def test_existing_public_id_can_be_reused_across_inputs(self):
        first = Source('곡 신청 기능을 제공한다.')
        prior, report = self.inspect(StructuredDraft(fields=[field('release_scope.features.name', '곡 신청', first.text, key='song')]), first)
        self.assertEqual(report.issues, [])
        before = prior.state.model_copy(deep=True)
        fid = next(iter(before.public_ids.values()))
        source = Source('곡 신청 화면에 곡 제목을 입력한다.')
        screen = field('user_experience.screens.screen_or_step', '곡 신청 화면', '곡 신청 화면', key='screen')
        relation = field('user_experience.screens.related_features', ['unknown'], source.text, key='screen')
        fixed = relation.model_copy(update={'value': [fid]})
        updated, after, errors = self.repair(StructuredDraft(fields=[screen, relation]), StructuredPatch(upsert=[fixed]), source, prior.state)
        self.assertEqual(errors, [])
        self.assertEqual(after.issues, [])
        trial, _ = self.inspect(updated, source, prior.state)
        self.assertEqual(self.template.export(trial.state)['user_experience']['screens'][0]['related_features'], [fid])
        self.assertEqual(prior.state, before)

    def test_quote_hints_are_verbatim_candidates_not_automatic_evidence(self):
        hints = structural_quote_hints(self.draft, {(self.bad.path, None)}, self.text)
        self.assertEqual(len(hints), 1)
        self.assertIn('대출 기간은 14일이다.', hints[0]['source_candidates'])
        self.assertTrue(all(locate(self.text, q) is not None for q in hints[0]['source_candidates']))
        self.assertEqual(self.draft.fields[1], self.bad)
        self.assertEqual(structural_quote_hints(self.draft, set(), self.text), [])

    def test_outside_current_window_quote_is_not_accepted(self):
        source = Source('이전 문서에 14일. 현재 문서에는 7일.')
        start = source.text.index('현재')
        bad = field('data_rules.storage_and_management', '7일', '이전 문서에 14일.')
        draft = StructuredDraft(fields=[bad])
        _, report = inspect_candidate(self.template, self.base, draft, source, start, len(source.text))
        self.assertTrue(any('invalid_quote' in e for e in report.issues))
        fixed = bad.model_copy(update={'quotes': ['현재 문서에는 7일.']})
        updated, after, errors = inspect_structural_repair(self.template, self.base, draft,
            StructuredPatch(upsert=[fixed]), report, source, start, len(source.text))
        self.assertEqual(errors, [])
        self.assertEqual(after.issues, [])
        trial, _ = inspect_candidate(self.template, self.base, updated, source, start, len(source.text))
        evidence = trial.state.cells[bad.path].evidence[0]
        self.assertEqual(evidence.start, start)
        self.assertEqual(source.text[evidence.start:evidence.end], evidence.quote)

    def test_scope_context_is_read_only_and_semantic_payload_unchanged(self):
        name = field('data_rules.fields.name', '온도', '온도', key='sensor')
        purpose = field('data_rules.fields.purpose', '측정', '잘못된 인용', key='sensor')
        unrelated = field('overview.summary', '관측', '관측')
        draft = StructuredDraft(fields=[name, purpose, unrelated])
        payload = {'fields': self.template.fields, 'identities': IDENTITIES,
                   'previous_draft': draft.model_dump(mode='json'), 'repair_kind': 'structure',
                   'repair_targets': [{'path': purpose.path, 'key': 'sensor'}]}
        out = model_payload(payload)
        self.assertEqual([f['field'] for f in out['previous_draft']['rows'][0]['facts']], ['purpose'])
        self.assertEqual([f['field'] for f in out['repair_row_context']['rows'][0]['facts']], ['name'])
        self.assertEqual(out['previous_draft']['sections'], [])
        semantic = model_payload({**payload, 'repair_kind': 'semantic'})
        self.assertNotIn('repair_row_context', semantic)
        self.assertEqual(len(semantic['previous_draft']['rows'][0]['facts']), 2)
        self.assertEqual(len(semantic['previous_draft']['sections']), 1)

    def test_all_writable_schema_paths_use_same_repair_contract(self):
        # 모든 스키마 필드의 구조를 검사한다. 이 합성 원문의 의미 품질 검사는 아니다.
        source = Source('테스트 원문에 명시한 값이다.')
        for path, kind in self.template.fields.items():
            if path in SYSTEM_OWNED_PATHS:
                continue
            with self.subTest(path=path):
                group, _, leaf = path.rpartition('.')
                key = 'item' if group in IDENTITIES else None
                siblings = []
                if group in IDENTITIES and leaf != IDENTITIES[group]:
                    siblings.append(field(group + '.' + IDENTITIES[group], '항목 이름', source.text, key=key))
                if path in FEATURE_LINK_PATHS:
                    siblings.append(field('release_scope.features.name', '기능 이름', source.text, key='feature'))
                    value = ['feature']
                else:
                    value = {'text': '검증값', 'list': ['검증값'], 'bool': False}[kind]
                good = field(path, value, source.text, key=key)
                bad = good.model_copy(update={'quotes': ['원문에 없는 인용']})
                draft = StructuredDraft(fields=[*siblings, bad])
                updated, report, errors = self.repair(draft, StructuredPatch(upsert=[good]), source)
                self.assertEqual(errors, [])
                self.assertEqual(report.issues, [])
                self.assertEqual(updated.fields[:len(siblings)], siblings)
                trial, _ = self.inspect(updated, source)
                validate_state(self.template, trial.state)

    def test_unknown_or_system_owned_field_removal_does_not_touch_valid_values(self):
        for path in ['overview.nonexistent', 'release_scope.features.id']:
            with self.subTest(path=path):
                bad = field(path, '임의 값', self.text, key='x' if path.endswith('.id') else None)
                draft = StructuredDraft(fields=[self.good, bad])
                updated, report, errors = self.repair(draft, StructuredPatch(remove=[target(bad)]))
                self.assertEqual(errors, [])
                self.assertEqual(report.issues, [])
                self.assertEqual(updated.fields, [self.good])

    def test_missing_evidence_is_repaired_with_real_source_quote(self):
        bad = self.bad.model_copy(update={'quotes': []})
        draft = StructuredDraft(fields=[self.good, bad])
        updated, report, errors = self.repair(draft, StructuredPatch(upsert=[self.fixed]))
        self.assertEqual(errors, [])
        self.assertEqual(report.issues, [])
        trial, _ = self.inspect(updated)
        self.assertEqual(trial.state.cells[bad.path].evidence[0].quote, '대출 기간은 14일이다.')

    def test_conflicting_base_value_is_not_overwritten(self):
        prior_source = Source('기존 프로젝트명은 도서 관리다.')
        prior, report = self.inspect(StructuredDraft(fields=[field('overview.project_name', '도서 관리', prior_source.text)]), prior_source)
        self.assertEqual(report.issues, [])
        before = prior.state.model_copy(deep=True)
        new_source = Source('프로젝트명은 회의실 관리다.')
        conflict = field('overview.project_name', '회의실 관리', new_source.text)
        draft = StructuredDraft(fields=[conflict])
        _, report = self.inspect(draft, new_source, prior.state)
        self.assertTrue(any('conflicting_existing_value' in e for e in report.issues))
        _, _, errors = self.repair(draft, StructuredPatch(upsert=[conflict]), new_source, prior.state)
        self.assertEqual(errors[0], 'structural_repair_no_effect')
        self.assertEqual(prior.state, before)

    def test_external_object_patch_replacement_is_supported(self):
        obj = ObjectPatch.model_validate({'remove': [{'group': 'data_rules', 'key': None, 'fields': ['storage_and_management']}],
            'upsert': {'sections': [{'section': 'data_rules', 'facts': [{'field': 'storage_and_management',
                'value': self.fixed.value, 'quotes': self.fixed.quotes, 'mode': 'set'}]}], 'rows': []}})
        patch = to_patch(obj, self.draft)
        updated, report, errors = self.repair(self.draft, patch)
        self.assertEqual(errors, [])
        self.assertEqual(report.issues, [])
        self.assertEqual(updated.fields, [self.good, self.fixed])


# 모델 호출과 구조 복구의 통합 검사는 공통 runtime을 실제 실행한다.
class StructuralGraphIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.template = Template(TEMPLATE)
        self.source = '도서 검색을 제공한다. 사용자는 회원이다. 기록은 30일 보관한다.'
        self.base = ProjectState()
        self.good_fields = [field('overview.summary', '도서 검색', '도서 검색을 제공한다.'),
                            field('user_problem.target_users', '회원', '사용자는 회원이다.'),
                            field('data_rules.storage_and_management', '30일', '기록은 30일 보관한다.')]
        self.bad_fields = [f.model_copy(update={'quotes': ['원문에 존재하지 않는 인용']}) for f in self.good_fields]
        self.calls = []
        self.events = []

    def processor(self, patches):
        patches = iter(patches)

        def extract(payload):
            self.calls.append(('extract', payload))
            return StructuredDraft(fields=self.bad_fields)

        def correct(payload):
            self.calls.append(('correct', payload))
            return next(patches)

        def review(payload):
            self.calls.append(('review', payload))
            return StructuredVerdict(valid=True, issues=[])

        return SimpleNamespace(template=self.template, fields=self.template.fields,
            model=SimpleNamespace(structured_extract=extract, structured_correct=correct, structured_review=review))

    def run_initial(self, patches, budget, source_name=None):
        from extraction.structured_initial import ingest_initial
        return ingest_initial(self.processor(patches), self.base, self.source, source_name,
            budget=budget, trace=lambda stage, data: self.events.append((stage, data)))

    def test_three_progressing_repairs_use_shared_budget_and_reach_review(self):
        from core.model_runtime import RecoveryBudget
        budget = RecoveryBudget(remaining=4)
        result = self.run_initial([StructuredPatch(upsert=[f]) for f in self.good_fields], budget, 'sample.txt')
        self.assertEqual([kind for kind, _ in self.calls], ['extract', 'correct', 'correct', 'correct', 'review'])
        self.assertEqual(budget.remaining, 1)
        self.assertEqual(result.state.documents, [Source(self.source).digest])
        self.assertTrue(result.source_review_verified)
        self.assertEqual(self.base, ProjectState())
        validate_state(self.template, result.state)
        self.assertEqual([len(d['remaining_issues']) for s, d in self.events if s == 'structured_initial_structure_patch'], [2, 1, 0])

    def test_unchanged_patch_is_retried_before_being_applied(self):
        from core.model_runtime import RecoveryBudget
        budget = RecoveryBudget(remaining=4)
        result = self.run_initial([StructuredPatch(upsert=[self.bad_fields[0]]),
            StructuredPatch(upsert=self.good_fields)], budget)
        self.assertTrue(result.source_review_verified)
        correct = [payload for kind, payload in self.calls if kind == 'correct']
        self.assertEqual(len(correct), 2)
        self.assertIn('structural_repair_no_effect', correct[1]['recovery_feedback']['issues'])
        self.assertEqual(budget.remaining, 2)
        self.assertEqual(len([1 for stage, _ in self.events if stage == 'structured_initial_structure_patch']), 1)

    def test_budget_exhaustion_does_not_commit_partial_data(self):
        from core.model_runtime import RecoveryBudget
        from core.model_runtime import ModelError
        budget = RecoveryBudget(remaining=1)
        with self.assertRaises(ModelError) as error:
            self.run_initial([StructuredPatch(upsert=[self.good_fields[0]])], budget)
        self.assertEqual(error.exception.failed_stage, 'structured_validation')
        self.assertEqual(budget.remaining, 0)
        self.assertEqual(self.base, ProjectState())
        self.assertNotIn('review', [kind for kind, _ in self.calls])

    def test_repeated_wrong_patch_stops_with_validation_error(self):
        from core.model_runtime import RecoveryBudget
        from core.model_runtime import ModelError
        budget = RecoveryBudget(remaining=4)
        no_effect = StructuredPatch(upsert=[self.bad_fields[0]])
        with self.assertRaises(ModelError) as error:
            self.run_initial([no_effect, no_effect], budget)
        self.assertIn('structural_repair_no_effect', error.exception.issues)
        self.assertEqual(self.base, ProjectState())
        self.assertEqual([kind for kind, _ in self.calls], ['extract', 'correct', 'correct'])
        self.assertNotIn('structured_initial_structure_patch', [stage for stage, _ in self.events])


if __name__ == '__main__':
    unittest.main()
