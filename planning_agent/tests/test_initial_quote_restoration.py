"""초기 추출/교정 인용 복원 회귀 검사. 외부 API 호출 없음."""
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.model_runtime import RecoveryBudget
from core.planning_logic import Source, locate, source_evidence, review_segments
from core.planning_schema import ProjectState, Template, validate_state
from extraction.structured_initial import (
    StructuredDraft, StructuredField, StructuredPatch, StructuredVerdict,
    SemanticIssue, SemanticTarget, resolve_initial_quote, inspect_candidate,
    inspect_structural_repair, invalid_structural_quote_count,
    structural_quote_hints, ingest_initial,
)

TEMPLATE = Path(__file__).resolve().parents[1] / 'templates' / 'planning-template.json'
PATH = 'overview.summary'
TEXT = '도서 신청 서비스는 검색, 신청, 취소 기능을 제공한다.'
SHORT = '도서 신청 서비스는 ... 취소 기능을 제공한다.'


def field(path=PATH, value='도서 신청', quotes=None):
    return StructuredField(path=path, value=value, quotes=[SHORT] if quotes is None else quotes)


class InitialQuoteRestorationTests(unittest.TestCase):
    def setUp(self):
        self.template = Template(TEMPLATE)
        self.base = ProjectState()

    def inspect(self, draft, text=TEXT, start=0, end=None):
        return inspect_candidate(self.template, self.base, draft, Source(text), start,
                                 len(text) if end is None else end)

    def test_exact_quote_unchanged(self):
        for quote in (TEXT, '검색, 신청', '  검색, 신청  '):
            self.assertEqual(resolve_initial_quote(TEXT, quote), quote)

    def test_ellipsis_restores_entire_original_sentence(self):
        for quote in (SHORT, SHORT.replace('...', '…'), '도서 신청 서비스는 ... 신청, 취소 ... 기능을 제공한다.'):
            with self.subTest(quote=quote):
                self.assertEqual(resolve_initial_quote(TEXT, quote), TEXT)

    def test_unique_sentence_in_document(self):
        self.assertEqual(resolve_initial_quote('소개 문장. ' + TEXT + ' 추가 설명.', SHORT), TEXT)

    def test_ambiguous_or_repeated_sentence_rejected(self):
        for text in (TEXT + ' ' + TEXT, TEXT + ' 도서 신청 서비스는 조회, 취소 기능을 제공한다.'):
            self.assertIsNone(resolve_initial_quote(text, SHORT))

    def test_unanchored_short_reverse_or_cross_sentence_rejected(self):
        for quote in ('... 취소 기능을 제공한다.', '도서 신청 서비스는 ...',
                      '도서 ... 취소 기능을 제공한다.', '취소 기능을 제공한다. ... 도서 신청 서비스는'):
            self.assertIsNone(resolve_initial_quote(TEXT, quote), quote)
        self.assertIsNone(resolve_initial_quote('도서 신청 서비스는 검색을 제공한다. 취소 기능을 제공한다.', SHORT))

    def test_whitespace_and_period_variation(self):
        original = '사용자는 도서 검색을 할 수 있다.'
        for quote in ('사용자는 도서검색을 할 수 있다.', '사용자는 도서 검색을 할수있다.',
                      '사용자는 도서 검색을 할 수 있다', '사용자는   도서 검색을 할 수 있다.'):
            self.assertIsNotNone(resolve_initial_quote(original, quote), quote)
        self.assertEqual(resolve_initial_quote('사용자는 도서 검색을 할 수 있다', original),
                         '사용자는 도서 검색을 할 수 있다')

    def test_only_known_equivalent_endings(self):
        for original, variant in [('회원만 검색할 수 있다.', '회원만 검색할 수 있어.'),
                                  ('신청을 취소해야 한다.', '신청을 취소해야 합니다.'),
                                  ('중복 신청을 허용하지 않는다.', '중복 신청을 허용하지 않아.'),
                                  ('관리자는 취소할 수 없다.', '관리자는 취소할 수 없습니다.')]:
            self.assertEqual(resolve_initial_quote(original, variant), original)

    def test_numbers_units_roles_negation_and_unknown_text_rejected(self):
        for original, wrong in [('대출 기간은 최대 14일이다.', '대출 기간은 최대 41일이다.'),
                                ('대출 기간은 최대 14일이다.', '대출 기간은 최대 1 4일이다.'),
                                ('대출 기간은 최대 14일이다.', '대출 기간은 최대 14주이다.'),
                                ('회원만 검색할 수 있다.', '관리자만 검색할 수 있어.'),
                                ('회원은 취소할 수 없다.', '회원은 취소할 수 있어.'),
                                ('회원은 취소할 수 있다.', '회원은 취소할 수 없어.'),
                                ('회원은 검색할 수 있다.', '회원은 예약할 수 있다.'),
                                ('대출 기간은 최대 14일이다.', '대출 기간은 ... 최대 41일이다.'),
                                (TEXT, '전혀 다른 문장'), (TEXT, '')]:
            with self.subTest(original=original, wrong=wrong):
                self.assertIsNone(resolve_initial_quote(original, wrong))

    def test_omission_preserves_negative_and_numeric_context(self):
        original = '일반 회원은 14일 이후에는 대출할 수 없고 관리자에게 문의해야 한다.'
        self.assertEqual(resolve_initial_quote(original, '일반 회원은 ... 관리자에게 문의해야 한다.'), original)

    def test_no_global_locate_or_update_evidence_relaxation(self):
        self.assertIsNone(locate(TEXT, SHORT))
        with self.assertRaises(Exception):
            source_evidence(Source(TEXT), 0, len(TEXT), [SHORT])

    def test_state_offsets_value_raw_draft_and_existing_state_preserved(self):
        text = '앞선 문서. ' + TEXT + ' 다음 문서.'
        start = text.index(TEXT)
        draft = StructuredDraft(fields=[field()]); before = draft.model_copy(deep=True)
        result, report = self.inspect(draft, text, start, start + len(TEXT))
        self.assertFalse(report.issues)
        self.assertEqual(draft, before); self.assertEqual(self.base, ProjectState())
        self.assertEqual(report.normalized.fields[0].quotes, [TEXT])
        cell = result.state.cells[PATH]; self.assertEqual(cell.value, draft.fields[0].value)
        evidence = cell.evidence[0]
        self.assertEqual((evidence.start, evidence.end, evidence.quote, evidence.digest),
                         (start, start+len(TEXT), TEXT, Source(text).digest))
        self.assertEqual(report.conversions[0]['kind'], 'source_quote_restored')
        validate_state(self.template, result.state)

    def test_outside_window_still_rejected(self):
        text = TEXT + ' 추가 문서에는 신청자 이름이 있다.'
        _, report = self.inspect(StructuredDraft(fields=[field()]), text, len(TEXT), len(text))
        self.assertTrue(any('invalid_quote' in item for item in report.issues))

    def test_mixed_valid_invalid_quotes_still_rejected_and_counted(self):
        draft = StructuredDraft(fields=[field(quotes=[SHORT, '없는 근거'])])
        result, report = self.inspect(draft)
        self.assertTrue(any('invalid_quote' in item for item in report.issues))
        self.assertEqual(result.state, self.base)
        self.assertEqual(invalid_structural_quote_count(draft, Source(TEXT), 0, len(TEXT)), 1)
        hints = structural_quote_hints(draft, {(PATH, None)}, TEXT)
        self.assertEqual([h['invalid_quote'] for h in hints], ['없는 근거'])

    def test_empty_evidence_and_invalid_type_still_rejected(self):
        for item, reason in ((field(quotes=[]), 'missing_evidence'),
                             (field(value=True), 'type')):
            _, report = self.inspect(StructuredDraft(fields=[item]))
            self.assertTrue(any(reason in x for x in report.issues), report.issues)

    def test_structural_patch_accepts_restored_quote(self):
        draft = StructuredDraft(fields=[field(quotes=['없는 근거'])])
        _, report = self.inspect(draft)
        updated, checked, errors = inspect_structural_repair(self.template, self.base, draft,
            StructuredPatch(upsert=[field()]), report, Source(TEXT), 0, len(TEXT))
        self.assertFalse(errors); self.assertFalse(checked.issues)
        self.assertEqual(checked.normalized.fields[0].quotes, [TEXT])
        self.assertEqual(updated.fields[0].quotes, [SHORT])

    def test_initial_flow_skips_unnecessary_repair_but_runs_semantic_review(self):
        calls=[]; events=[]; budget=RecoveryBudget(4)
        def extract(_): calls.append('extract'); return StructuredDraft(fields=[field()])
        def review(_): calls.append('review'); return StructuredVerdict(valid=True,issues=[])
        def correct(_): self.fail('복원 가능한 인용으로 교정을 호출하면 안 된다.')
        processor=SimpleNamespace(model=SimpleNamespace(structured_extract=extract,structured_review=review,
                  structured_correct=correct),template=self.template,fields=self.template.fields)
        result=ingest_initial(processor,self.base,TEXT,'test.txt',budget=budget,
                              trace=lambda stage,data:events.append((stage,data)))
        self.assertEqual(calls,['extract','review']);self.assertEqual(budget.remaining,4)
        self.assertTrue(result.source_review_verified)
        self.assertTrue(any(stage=='structured_initial_normalized' for stage,_ in events))
        self.assertEqual(result.state.cells[PATH].evidence[0].quote,TEXT)

    def test_semantic_patch_uses_same_restoration_and_reviews_result(self):
        text = TEXT + ' 회원만 검색, 신청, 취소 기능을 사용할 수 있다.'
        policy='policies.eligibility_and_permissions'; calls=[]
        issue=SemanticIssue(kind='missing',description='권한 누락',source_indices=[1],
                            targets=[SemanticTarget(path=policy,action='upsert')])
        reviews=iter([StructuredVerdict(valid=False,issues=[issue]),StructuredVerdict(valid=True,issues=[])])
        def review(payload): calls.append(('review',payload));return next(reviews)
        def correct(_): calls.append(('correct',None));return StructuredPatch(upsert=[
            field(path=policy,value='회원만 사용',quotes=['회원만 검색, 신청, ... 기능을 사용할 수 있다.'])])
        processor=SimpleNamespace(model=SimpleNamespace(structured_extract=lambda _:StructuredDraft(fields=[field()]),
                 structured_review=review,structured_correct=correct),template=self.template,fields=self.template.fields)
        budget=RecoveryBudget(4)
        result=ingest_initial(processor,self.base,text,'test.txt',budget=budget)
        self.assertEqual([a for a,_ in calls],['review','correct','review'])
        self.assertEqual(budget.remaining,3);self.assertTrue(result.source_review_verified)
        self.assertEqual(result.state.cells[policy].evidence[0].quote,review_segments(text)[1])
        self.assertEqual(result.state.cells[PATH].value,'도서 신청')

    def test_restored_evidence_does_not_bypass_semantic_review(self):
        issue=SemanticIssue(kind='distorted',description='실제 기능이 왜곡됨',source_indices=[0],
                            targets=[SemanticTarget(path=PATH,action='upsert')])
        processor=SimpleNamespace(model=SimpleNamespace(structured_extract=lambda _:StructuredDraft(
            fields=[field(value='도서 신청은 금지됨')]), structured_review=lambda _:StructuredVerdict(valid=False,issues=[issue]),
            structured_correct=lambda _:self.fail('예산이 없으면 교정 불가')),template=self.template,fields=self.template.fields)
        result=ingest_initial(processor,self.base,TEXT,'test.txt',budget=RecoveryBudget(0))
        self.assertFalse(result.source_review_verified); self.assertTrue(result.reviews)
        self.assertEqual(result.state.cells[PATH].evidence[0].quote,TEXT)


if __name__ == '__main__':
    unittest.main()
