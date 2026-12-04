"""기능의 정확한 표시명과 내부 키가 다른 경우의 회귀 테스트."""
import unittest
from pathlib import Path

from core.planning_schema import ProjectState, Template, validate_state
from core.planning_logic import Source
from extraction.structured_initial import (
    StructuredDraft, StructuredField, inspect_candidate, normalize_draft,
)

TEMPLATE = Path(__file__).resolve().parents[1] / 'templates' / 'planning-template.json'


class FeatureNameReferenceTests(unittest.TestCase):
    def setUp(self):
        self.template = Template(TEMPLATE)
        self.base = ProjectState()
        self.source = Source('도서 검색 및 조회 기능과 검색어를 제공한다.')

    def field(self, path, key, value=None, refs=None):
        return StructuredField(path=path, local_key=key, value=value,
                               quotes=[self.source.text], feature_keys=refs or [])

    def draft(self, refs, extra=(), *, carrier=False):
        feature = self.field('release_scope.features.name', 'search', '도서 검색 및 조회')
        data = self.field('data_rules.fields.name', 'query', '검색어', refs if carrier else None)
        links = [] if carrier else [self.field('data_rules.fields.related_features', 'query', refs)]
        return StructuredDraft(fields=[feature, *extra, data, *links])

    def inspect(self, draft):
        return inspect_candidate(self.template, self.base, draft, self.source, 0, len(self.source.text))

    def test_exact_display_name_resolves_to_public_id(self):
        draft = self.draft(['도서 검색 및 조회'])
        before = draft.model_copy(deep=True)
        result, report = self.inspect(draft)
        self.assertEqual(report.issues, [])
        doc = self.template.export(result.state)
        self.assertEqual(doc['data_rules']['fields'][0]['related_features'],
                         [doc['release_scope']['features'][0]['id']])
        validate_state(self.template, result.state)
        self.assertEqual(draft, before)
        self.assertEqual(self.base, ProjectState())

    def test_existing_local_key_and_name_deduplicate(self):
        result, report = self.inspect(self.draft(['search', '도서 검색 및 조회']))
        self.assertEqual(report.issues, [])
        self.assertEqual(len(self.template.export(result.state)['data_rules']['fields'][0]['related_features']), 1)

    def test_name_on_carrier_is_normalized(self):
        result, report = self.inspect(self.draft(['도서 검색 및 조회'], carrier=True))
        self.assertEqual(report.issues, [])
        self.assertEqual(len(self.template.export(result.state)['data_rules']['fields'][0]['related_features']), 1)

    def test_ambiguous_name_not_guessed(self):
        other = self.field('release_scope.features.name', 'other', '도서 검색 및 조회')
        _, report = self.inspect(self.draft(['도서 검색 및 조회'], [other]))
        self.assertTrue(any('ambiguous_feature_reference' in e for e in report.issues))

    def test_unknown_name_and_id_still_rejected(self):
        for ref in ['도서 검색', 'FEAT-999', 'unknown']:
            with self.subTest(ref=ref):
                _, report = self.inspect(self.draft([ref]))
                self.assertTrue(any('unknown_feature_reference:' + ref in e for e in report.issues))

    def test_normalization_does_not_create_new_feature(self):
        draft = self.draft(['도서 검색 및 조회'])
        normalized, issues = normalize_draft(self.template, self.base, draft, self.source, 0, len(self.source.text))
        self.assertEqual(issues, [])
        self.assertEqual(len(normalized.fields), len(draft.fields))
        self.assertEqual(normalized.fields[-1].feature_keys, ['search'])
        self.assertEqual(normalized.fields[-1].quotes, draft.fields[-1].quotes)


if __name__ == '__main__':
    unittest.main()
