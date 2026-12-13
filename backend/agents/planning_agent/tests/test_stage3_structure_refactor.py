# 구조 리팩토링의 의존 방향, 계약 호환, 검토/교정/검증 독립성 회귀 검사.
import ast
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from dataclasses import FrozenInstanceError
from core.model_runtime import RecoveryBudget
from core.planning_schema import IDENTITIES, ProjectState, Template, validate_state
from core.planning_logic import Source
from core.response_normalization import normalize_model_response
from extraction import structured_initial as legacy_initial, semantic_reviewer as reviewer_module, semantic_validator as validator_module
from extraction.structured_contracts import StructuredDraft, StructuredField, StructuredPatch, StructuredVerdict, CoverageVerdict
from extraction.structured_candidate import inspect_candidate
from extraction.semantic_references import actual_location, read_cells, candidate_aliases
from extraction.semantic_correction import build_correction_plan, semantic_permissions
from extraction.semantic_correction import correction_request
from extraction.semantic_validator import validate_semantic_correction, new_change_errors
from extraction.semantic_reviewer import SemanticReviewer
from tests.test_stage3_semantic_review import TEMPLATE, TEXT, SEG, SUMMARY, POLICY, STORAGE, F, D, field, issue, verdict, loc, coverage_from_request

ROOT = Path(__file__).resolve().parents[1]


class DependencyTests(unittest.TestCase):
    def test_core_and_extraction_have_no_import_cycle(self):
        # 함수 안의 지연 import도 모듈 간 의존성으로 포함한다.
        files = {'.'.join(p.relative_to(ROOT).with_suffix('').parts): p
                 for folder in ('core', 'extraction') for p in (ROOT / folder).glob('*.py')}
        edges = {name: set() for name in files}
        for name, p in files.items():
            for node in ast.walk(ast.parse(p.read_text(encoding='utf-8'))):
                if isinstance(node, ast.ImportFrom) and node.module in files:
                    edges[name].add(node.module)
                elif isinstance(node, ast.Import):
                    edges[name].update(a.name for a in node.names if a.name in files)
        visited, stack = set(), []
        def visit(name):
            self.assertNotIn(name, stack, '순환 의존: ' + ' → '.join(stack + [name]))
            if name in visited:
                return
            stack.append(name)
            for dep in sorted(edges[name]):
                visit(dep)
            stack.pop()
            visited.add(name)
        for name in edges:
            visit(name)

    def test_retired_modules_are_removed_and_not_imported(self):
        # 폐기된 모듈을 남겨 두어 이전 구현을 우연히 호출하지 않도록 검사한다.
        retired = {'semantic_strategy', 'semantic_permissions', 'semantic_literals',
                   'semantic_guards', 'semantic_issues'}
        for name in retired:
            self.assertFalse((ROOT / 'extraction' / (name + '.py')).exists(), name)
        # venv, 출력 폴더 및 사용자 데이터는 검사 대상이 아니다.
        paths = list(ROOT.glob('*.py'))
        for folder in ('core', 'extraction', 'document', 'proposals', 'questions', 'storage', 'updates', 'tests'):
            paths.extend((ROOT / folder).rglob('*.py'))
        for path in paths:
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                if isinstance(node, ast.ImportFrom):
                    self.assertNotIn(node.module, {'extraction.' + n for n in retired}, str(path))
                    if node.module == 'extraction':
                        self.assertFalse({a.name for a in node.names} & retired, str(path))
                elif isinstance(node, ast.Import):
                    self.assertFalse({a.name for a in node.names} & {'extraction.' + n for n in retired}, str(path))

    def test_compact_correction_does_not_import_reviewer_or_validator(self):
        # 교정 모듈이 검토 및 검증 상위 구현에 의존하지 않아야 한다.
        subprocess.run([sys.executable, '-c', 'import sys; import extraction.semantic_correction; '
                        'assert "extraction.semantic_reviewer" not in sys.modules; '
                        'assert "extraction.semantic_validator" not in sys.modules; '
                        'assert "extraction.semantic_coordinator" not in sys.modules'],
                       cwd=ROOT, check=True, capture_output=True, timeout=20)

    def test_contracts_do_not_import_coordinator(self):
        # 독립 프로세스에서 상위 업무 모듈 및 실제 SDK 없이 자료형만 로드한다.
        subprocess.run([sys.executable, '-c', 'import sys; import extraction.structured_contracts; '
                        'assert "extraction.structured_initial" not in sys.modules; '
                        'assert "extraction.semantic_coordinator" not in sys.modules; '
                        'assert "planning_agent" not in sys.modules; assert "planning_graph" not in sys.modules'],
                       cwd=ROOT, check=True, capture_output=True, timeout=20)

    def test_validator_import_does_not_require_coordinator_or_sdk(self):
        subprocess.run([sys.executable, '-c', 'import sys; import extraction.semantic_validator; '
                        'assert "extraction.structured_initial" not in sys.modules; '
                        'assert "extraction.semantic_coordinator" not in sys.modules; '
                        'assert "extraction.semantic_reviewer" not in sys.modules; '
                        'assert "planning_agent" not in sys.modules; assert "planning_graph" not in sys.modules'],
                       cwd=ROOT, check=True, capture_output=True, timeout=20)

    def test_legacy_imports_are_same_objects(self):
        self.assertIs(legacy_initial.StructuredDraft, StructuredDraft)
        self.assertIs(legacy_initial.StructuredField, StructuredField)
        self.assertIs(legacy_initial.inspect_candidate, inspect_candidate)
        self.assertIs(reviewer_module.CoverageVerdict, CoverageVerdict)
        self.assertIs(reviewer_module.new_change_errors, new_change_errors)
        self.assertIs(validator_module.read_cells, read_cells)

    def test_model_runtime_no_extraction_dependency(self):
        tree = ast.parse((ROOT / 'core/model_runtime.py').read_text(encoding='utf-8'))
        self.assertFalse(any(isinstance(n, ast.ImportFrom) and (n.module or '').startswith('extraction.')
                             for n in ast.walk(tree)))
        from extraction.response_normalization import normalize_model_response as old_normalizer
        self.assertIs(old_normalizer, normalize_model_response)

    def test_review_contract_selection_unchanged(self):
        from extraction.semantic_reviewer import REVIEW_PROMPT, REVIEW_PROMPTS, REVIEW_SCHEMAS, semantic_review_contract
        for phase, schema in REVIEW_SCHEMAS.items():
            with self.subTest(phase=phase):
                self.assertEqual(semantic_review_contract(phase, True), (REVIEW_PROMPTS[phase], schema))
                self.assertEqual(semantic_review_contract(phase, False), (REVIEW_PROMPT, StructuredVerdict))
        self.assertEqual(semantic_review_contract('unknown', True), (REVIEW_PROMPT, StructuredVerdict))

    def test_actual_adapter_dispatches_same_contract(self):
        from extraction.semantic_reviewer import REVIEW_PROMPTS, REVIEW_SCHEMAS
        from providers.gpt.adapter import GPTExtractor as Adapter
        adapter = Adapter.__new__(Adapter)
        adapter.request = lambda payload, prompt, schema, *, review=False: (payload, prompt, schema, review)
        for phase, schema in REVIEW_SCHEMAS.items():
            payload = {'review_phase': phase}
            with self.subTest(phase=phase):
                self.assertEqual(adapter.structured_review(payload), (payload, REVIEW_PROMPTS[phase], schema, True))


class IndependentComponentTests(unittest.TestCase):
    def setUp(self):
        self.template = Template(TEMPLATE)
        self.base = ProjectState()
        self.source = Source(TEXT)
        draft = StructuredDraft(fields=[field(SUMMARY, '자료 신청 서비스'), field(F+'name', '자료 신청', 3, 'apply')])
        self.candidate, report = inspect_candidate(self.template, self.base, draft, self.source, 0, len(TEXT))
        self.assertFalse(report.issues)
        self.draft = report.normalized
        self.payload = {'source_text': TEXT, 'previous_context': '', 'fields': self.template.fields,
                        'identities': {k: v for k,v in IDENTITIES.items() if k in self.template.rows},
                        'existing': self.template.export(self.base)}

    def plan(self, v, scoped=True):
        return build_correction_plan(v, self.template, len(SEG), self.draft, self.candidate.state, scoped=scoped)

    def validate(self, patch, v):
        return validate_semantic_correction(patch, template=self.template, base=self.base,
            draft=self.draft, previous_state=self.candidate.state, verdict=v, plan=self.plan(v),
            source=self.source, start=0, end=len(TEXT), segments=SEG, scoped=True,
            field_audit_required=True, revision=1, trace=None)

    def test_read_resolution_same_as_readable_location(self):
        aliases = candidate_aliases(self.draft, self.candidate.state)
        for target in (loc(SUMMARY), loc(F[:-1], 'apply'), loc(F+'name', 'FEAT-001'),
                       loc(F[:-1]), loc(F+'id','apply'), loc(F+'name','wrong'), loc(SUMMARY,'apply')):
            with self.subTest(target=target):
                self.assertEqual(actual_location(target,self.template,self.candidate.state,aliases),
                                 bool(read_cells(target,self.template,self.candidate.state,aliases)))

    def test_plan_has_same_original_permissions(self):
        v = verdict(issue(POLICY))
        expected, _ = semantic_permissions(v,self.template,len(SEG),draft=self.draft,existing_state=self.candidate.state)
        plan = self.plan(v,scoped=False)
        self.assertEqual(plan.original_allowed,expected)
        self.assertEqual(plan.allowed,expected)
        with self.assertRaises(FrozenInstanceError):
            plan.allowed = frozenset()

    def test_new_row_plan_keeps_minimum_scope(self):
        v = verdict(issue(D[:-1], '기록', index=2))
        plan = self.plan(v)
        self.assertEqual(plan.allowed, {(D+'name','기록','upsert'),(D+'purpose','기록','upsert')})
        self.assertEqual(plan.new_row_scopes,{(D[:-1],'기록')})
        self.assertNotIn((D+'required','기록','upsert'),plan.allowed)

    def test_request_and_validation_use_same_plan(self):
        v = verdict(issue(POLICY))
        plan = self.plan(v)
        request = correction_request(self.payload,1,plan,v,self.draft,self.candidate.state,self.template,SEG,
                                     scoped=True,field_audit_required=True,rejected_feedback=None)
        self.assertEqual({(t['path'],t['local_key'],t['action']) for t in request['repair_targets']},plan.allowed)
        self.assertEqual(request['repair_targets'][0]['source_indices'],[1])
        self.assertNotIn('repair_targets',self.payload)

    def test_valid_patch_returns_separate_candidate(self):
        v = verdict(issue(POLICY))
        patch = StructuredPatch(upsert=[field(POLICY,SEG[1],1)])
        before = self.candidate.state.model_copy(deep=True)
        draft = self.draft.model_copy(deep=True)
        raw = patch.model_copy(deep=True)
        result = self.validate(patch,v)
        self.assertFalse(result.errors)
        self.assertIsNotNone(result.candidate)
        self.assertEqual(self.candidate.state,before)
        self.assertEqual(self.draft,draft)
        self.assertEqual(patch,raw)
        self.assertEqual(self.base,ProjectState())
        validate_state(self.template,result.candidate.state)
        self.assertEqual(self.template.export(result.candidate.state)['policies']['eligibility_and_permissions'],SEG[1])

    def test_invalid_patch_has_no_candidate(self):
        result = self.validate(StructuredPatch(upsert=[field(POLICY,SEG[1],1,quotes=['없는 인용'])]),verdict(issue(POLICY)))
        self.assertTrue(result.errors)
        self.assertIsNone(result.candidate)
        self.assertIsNone(result.patch)
        self.assertIsNone(result.draft)

    def test_out_of_scope_patch_has_no_candidate(self):
        result = self.validate(StructuredPatch(upsert=[field(SUMMARY,'잘못된 변경')]),verdict(issue(POLICY)))
        self.assertTrue(result.errors)
        self.assertIsNone(result.candidate)

    def test_partial_patch_keeps_independent_valid_field(self):
        v = verdict(issue(POLICY),issue(STORAGE,index=2))
        patch = StructuredPatch(upsert=[field(POLICY,SEG[1],1),field(STORAGE,SEG[2],2,quotes=['없는 인용'])])
        result = self.validate(patch,v)
        self.assertFalse(result.errors)
        self.assertEqual([f.path for f in result.patch.upsert],[POLICY])
        self.assertEqual(self.template.export(result.candidate.state)['policies']['eligibility_and_permissions'],SEG[1])
        self.assertIsNone(self.template.export(result.candidate.state)['data_rules']['storage_and_management'])

    def test_reviewer_sessions_do_not_share_ledger_or_modify_candidate(self):
        model = SimpleNamespace(supports_scoped_semantic_review=True,structured_review=coverage_from_request)
        a = SemanticReviewer(model,self.template,self.template.fields,TEXT,0,self.payload,RecoveryBudget(),None)
        b = SemanticReviewer(model,self.template,self.template.fields,TEXT,0,self.payload,RecoveryBudget(),None)
        before = self.candidate.state.model_copy(deep=True)
        result = a.review(self.candidate,self.draft)
        self.assertTrue(result.valid)
        self.assertTrue(a.ledger)
        self.assertFalse(b.ledger)
        self.assertEqual(self.candidate.state,before)
        self.assertEqual(a.budget.remaining,5)
        self.assertEqual(b.budget.remaining,5)


if __name__ == '__main__':
    unittest.main()
