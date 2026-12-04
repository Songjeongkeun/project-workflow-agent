"""의미 교정의 기능 연결 보존과 명시적 잘못된 연결 교체를 검사한다(API 호출 없음)."""
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, review_segments
from core.planning_schema import FEATURE_LINK_PATHS, IDENTITIES, ProjectState, Template, validate_state
from core.object_contract import CORRECT_PROMPT, from_draft, to_patch, typed_contract
from extraction.structured_initial import (
    StructuredDraft, StructuredField, StructuredPatch, StructuredPatchTarget,
    StructuredVerdict, SemanticIssue, SemanticTarget, REVIEW_PROMPT,
    apply_patch, ingest_initial, inspect_candidate, inspect_semantic_patch,
    preserve_missing_values, semantic_permissions,
)

TEMPLATE = Path(__file__).resolve().parents[1] / 'templates' / 'planning-template.json'
LINK = 'data_rules.fields.related_features'
TEXT = ('회원은 책을 검색한다. 회원은 책을 예약한다. 담당자는 책을 대여한다. '
        '검색 화면과 검색어와 검색 오류는 검색 기능과 관련된다. '
        '예약 기능도 검색어와 검색 화면과 검색 오류에 연결한다.')
OLD_QUOTE = '검색 화면과 검색어와 검색 오류는 검색 기능과 관련된다.'
NEW_QUOTE = '예약 기능도 검색어와 검색 화면과 검색 오류에 연결한다.'


def field(path, key, value=None, refs=(), quote=OLD_QUOTE, mode='set'):
    return StructuredField(path=path, local_key=key, value=value, feature_keys=list(refs),
                           quotes=[quote] if quote else [], mode=mode)


def issue(path=LINK, key='row', kind='relation', action='upsert', indices=(0,)):
    return SemanticIssue(kind=kind, description='기능 연결 검토', source_indices=list(indices),
                         targets=[SemanticTarget(path=path, local_key=key, action=action)])


def verdict(*issues):
    return StructuredVerdict(valid=not issues, issues=list(issues))


class FeatureLinkMergeTests(unittest.TestCase):
    def setUp(self):
        self.template = Template(TEMPLATE)
        self.source = Source(TEXT)
        self.base = ProjectState()
        self.features = [field('release_scope.features.name', 'search', '도서 검색', quote='회원은 책을 검색한다.'),
                         field('release_scope.features.name', 'reserve', '도서 예약', quote='회원은 책을 예약한다.'),
                         field('release_scope.features.name', 'lend', '도서 대여', quote='담당자는 책을 대여한다.')]
        self.old = field(LINK, 'row', refs=['search', 'lend'])
        self.add = field(LINK, 'row', ['reserve'], quote=NEW_QUOTE)
        self.draft = self.make_draft(LINK, self.old)

    def make_draft(self, path, old=None):
        parent = path.rpartition('.')[0]
        names = {'data_rules.fields': '검색어', 'user_experience.screens': '검색 화면',
                 'policies.exceptions': '검색 오류'}
        return StructuredDraft(fields=[*self.features,
            field(parent + '.' + IDENTITIES[parent], 'row', names[parent]),
            *([old] if old is not None else [])])

    def merge(self, patch=None, review=None, draft=None):
        return preserve_missing_values(draft or self.draft, patch or StructuredPatch(upsert=[self.add]),
                                       review or verdict(issue()), self.template, len(review_segments(TEXT)))

    def inspect(self, draft):
        return inspect_candidate(self.template, self.base, draft, self.source, 0, len(TEXT))

    def test_relation_addition_preserves_existing_keys_quotes_and_order(self):
        raw = StructuredPatch(upsert=[self.add]); before = self.draft.model_copy(deep=True)
        merged = self.merge(raw)
        self.assertEqual(merged.upsert[0].feature_keys, ['search', 'lend', 'reserve'])
        self.assertIsNone(merged.upsert[0].value)
        self.assertEqual(merged.upsert[0].quotes, [OLD_QUOTE, NEW_QUOTE])
        self.assertEqual(raw.upsert, [self.add]); self.assertEqual(self.draft, before)
        candidate, report = self.inspect(apply_patch(self.draft, merged))
        self.assertEqual(report.issues, [])
        doc = self.template.export(candidate.state)
        self.assertEqual(doc['data_rules']['fields'][0]['related_features'], ['FEAT-001', 'FEAT-003', 'FEAT-002'])
        validate_state(self.template, candidate.state)
        self.assertEqual(self.base, ProjectState())

    def test_all_three_link_paths_missing_and_relation(self):
        for path in sorted(FEATURE_LINK_PATHS):
            for kind in ('missing', 'relation'):
                with self.subTest(path=path, kind=kind):
                    old = self.old.model_copy(update={'path': path})
                    add = self.add.model_copy(update={'path': path})
                    draft = self.make_draft(path, old)
                    patch = self.merge(StructuredPatch(upsert=[add]), verdict(issue(path, kind=kind)), draft)
                    candidate, report = self.inspect(apply_patch(draft, patch))
                    self.assertFalse(report.issues)
                    parent = path.rpartition('.')[0].split('.')
                    self.assertEqual(self.template.export(candidate.state)[parent[0]][parent[1]][0]['related_features'],
                                     ['FEAT-001', 'FEAT-003', 'FEAT-002'])

    def test_value_and_feature_keys_both_supported(self):
        old = self.old.model_copy(update={'feature_keys': [], 'value': ['search', 'lend']})
        add = self.add.model_copy(update={'value': ['reserve'], 'feature_keys': ['reserve']})
        merged = self.merge(StructuredPatch(upsert=[add]), draft=self.make_draft(LINK, old))
        self.assertEqual(merged.upsert[0].feature_keys, ['search', 'lend', 'reserve'])

    def test_duplicate_names_and_local_keys_resolve_once(self):
        add = self.add.model_copy(update={'value': ['search', '도서 검색', 'reserve', 'reserve']})
        candidate, report = self.inspect(apply_patch(self.draft, self.merge(StructuredPatch(upsert=[add]))))
        self.assertFalse(report.issues)
        self.assertEqual(self.template.export(candidate.state)['data_rules']['fields'][0]['related_features'],
                         ['FEAT-001', 'FEAT-003', 'FEAT-002'])

    def test_explicit_correction_replaces_wrong_link(self):
        for kind in ('distorted', 'unsupported', 'classification'):
            with self.subTest(kind=kind):
                patch = StructuredPatch(upsert=[self.add])
                merged = self.merge(patch, verdict(issue(kind=kind)))
                self.assertEqual(merged, patch)
                candidate, report = self.inspect(apply_patch(self.draft, merged))
                self.assertFalse(report.issues)
                self.assertEqual(self.template.export(candidate.state)['data_rules']['fields'][0]['related_features'], ['FEAT-002'])

    def test_mixed_add_and_wrong_link_allows_explicit_replacement(self):
        patch = StructuredPatch(upsert=[self.add])
        self.assertEqual(self.merge(patch, verdict(issue(), issue(kind='distorted'))), patch)

    def test_explicit_remove_unchanged(self):
        patch = StructuredPatch(remove=[StructuredPatchTarget(path=LINK, local_key='row')])
        review = verdict(issue(kind='unsupported', action='remove'))
        merged = self.merge(patch, review)
        self.assertEqual(merged, patch)
        candidate, report = self.inspect(apply_patch(self.draft, merged))
        self.assertFalse(report.issues)
        self.assertEqual(self.template.export(candidate.state)['data_rules']['fields'][0]['related_features'], [])

    def test_unknown_ref_and_ambiguous_ref_still_rejected(self):
        for ref in ('없는 기능', 'FEAT-999'):
            with self.subTest(ref=ref):
                patch = StructuredPatch(upsert=[self.add.model_copy(update={'value': [ref]})])
                _, report = self.inspect(apply_patch(self.draft, self.merge(patch)))
                self.assertTrue(any('unknown_feature_reference' in e for e in report.issues))
        extra = field('release_scope.features.name', 'other', '도서 예약', quote='회원은 책을 예약한다.')
        draft = StructuredDraft(fields=[*self.draft.fields, extra])
        patch = StructuredPatch(upsert=[self.add.model_copy(update={'value': ['도서 예약']})])
        _, report = self.inspect(apply_patch(draft, self.merge(patch, draft=draft)))
        self.assertTrue(any('ambiguous_feature_reference' in e for e in report.issues))

    def test_missing_or_invalid_evidence_not_hidden(self):
        for quotes, expected in (([], 'missing_evidence'), (['원문에 없는 인용'], 'invalid_quote'), ([''], 'invalid_quote')):
            with self.subTest(quotes=quotes):
                add = self.add.model_copy(update={'quotes': quotes})
                _, report = self.inspect(apply_patch(self.draft, self.merge(StructuredPatch(upsert=[add]))))
                self.assertTrue(any(expected in e for e in report.issues), report.issues)

    def test_invalid_format_or_empty_list_not_hidden(self):
        for add in (self.add.model_copy(update={'value': True}),
                    self.add.model_copy(update={'feature_keys': ['lend']}),
                    self.add.model_copy(update={'value': []}),
                    self.add.model_copy(update={'value': None})):
            with self.subTest(add=add):
                patch = StructuredPatch(upsert=[add]); merged = self.merge(patch)
                self.assertEqual(merged, patch)
                self.assertTrue(inspect_semantic_patch(self.draft, merged, {(LINK, 'row', 'upsert')}))

    def test_append_mode_not_silently_fixed(self):
        patch = StructuredPatch(upsert=[self.add.model_copy(update={'mode': 'append'})])
        self.assertEqual(self.merge(patch), patch)
        _, report = self.inspect(apply_patch(self.draft, patch))
        self.assertTrue(any('invalid_append_type' in e for e in report.issues))

    def test_invalid_scope_and_source_index_not_merged(self):
        for review in (verdict(issue(key='other')), verdict(issue(indices=(999,))), verdict(issue(action='remove'))):
            with self.subTest(review=review):
                patch = StructuredPatch(upsert=[self.add])
                self.assertEqual(self.merge(patch, review), patch)
                allowed, _ = semantic_permissions(review, self.template, len(review_segments(TEXT)))
                self.assertTrue(inspect_semantic_patch(self.draft, patch, allowed))

    def test_no_old_link_does_not_fabricate_one(self):
        draft = self.make_draft(LINK)
        patch = StructuredPatch(upsert=[self.add])
        self.assertEqual(self.merge(patch, draft=draft), patch)
        candidate, report = self.inspect(apply_patch(draft, patch))
        self.assertFalse(report.issues)
        self.assertEqual(self.template.export(candidate.state)['data_rules']['fields'][0]['related_features'], ['FEAT-002'])

    def test_structure_patch_still_replaces(self):
        candidate, report = self.inspect(apply_patch(self.draft, StructuredPatch(upsert=[self.add])))
        self.assertFalse(report.issues)
        self.assertEqual(self.template.export(candidate.state)['data_rules']['fields'][0]['related_features'], ['FEAT-002'])

    def test_object_contract_roundtrip(self):
        patch = self.merge()
        _, schema = typed_contract(self.template.fields, IDENTITIES)
        raw = schema.model_validate({'remove': [], 'upsert': from_draft(StructuredDraft(fields=patch.upsert)).model_dump(mode='json')})
        roundtrip = to_patch(raw, self.draft)
        self.assertEqual(roundtrip.upsert[0].value, ['search', 'lend', 'reserve'])
        self.assertIn('related_features', REVIEW_PROMPT)
        self.assertIn('kind=missing 또는 relation', CORRECT_PROMPT)

    def test_full_flow_reviews_merged_public_ids_and_preserves_other_fields(self):
        requests = []; reviews = iter([verdict(issue()), verdict()])
        def review(payload):
            requests.append(payload); return next(reviews)
        model = SimpleNamespace(structured_extract=lambda _: self.draft,
                                structured_review=review,
                                structured_correct=lambda _: StructuredPatch(upsert=[self.add]))
        processor = SimpleNamespace(model=model, template=self.template, fields=self.template.fields)
        budget = RecoveryBudget(4)
        result = ingest_initial(processor, self.base, TEXT, 'test.txt', budget=budget)
        self.assertTrue(result.source_review_verified)
        self.assertFalse(result.review_blocked)
        self.assertEqual(budget.remaining, 3)
        doc = self.template.export(result.state)
        self.assertEqual(doc['data_rules']['fields'][0]['related_features'], ['FEAT-001', 'FEAT-003', 'FEAT-002'])
        self.assertEqual(requests[-1]['candidate_json'], doc)
        self.assertEqual(len(requests[-1]['previous_changes']), 1)
        self.assertEqual(requests[-1]['previous_changes'][0]['after']['feature_keys'], ['search','lend','reserve'])
        self.assertEqual(requests[0]['candidate_json']['release_scope']['features'], doc['release_scope']['features'])
        validate_state(self.template, result.state)

    def test_full_flow_regression_still_rolls_back(self):
        reviews = iter([verdict(issue()), verdict(issue(kind='regression'))])
        model = SimpleNamespace(structured_extract=lambda _: self.draft,
                                structured_review=lambda _: next(reviews),
                                structured_correct=lambda _: StructuredPatch(upsert=[self.add]))
        processor = SimpleNamespace(model=model, template=self.template, fields=self.template.fields)
        result = ingest_initial(processor, self.base, TEXT, 'test.txt', budget=RecoveryBudget(4))
        self.assertTrue(result.review_blocked)
        self.assertEqual(self.template.export(result.state)['data_rules']['fields'][0]['related_features'], ['FEAT-001', 'FEAT-003'])


if __name__ == '__main__':
    unittest.main()
