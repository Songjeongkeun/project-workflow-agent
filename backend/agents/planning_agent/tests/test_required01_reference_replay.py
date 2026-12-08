"""2026-11-26 실패 로그 기반 회귀 검사. 실제 API를 호출하지 않는다."""
import json
import unittest
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from core.planning_logic import Source, review_segments
from core.planning_schema import Template, ProjectState, IDENTITIES
from core.model_runtime import RecoveryBudget
from extraction.semantic_correction import build_correction_plan
from extraction.semantic_coordinator import review_and_repair
from extraction.semantic_validator import assessment_errors, apply_assessments, validate_semantic_correction
from extraction.structured_candidate import inspect_candidate
from extraction.structured_contracts import StructuredDraft, StructuredPatch, StructuredField, AccuracyVerdict, IssueAuditVerdict, CoverageVerdict
from tests.test_stage3_semantic_review import recheck_response

ROOT = Path(__file__).resolve().parents[1]
LINK = 'data_rules.fields.related_features' 

class Required01ReferenceReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads((ROOT/'tests/fixtures/claude_required01_replay.json').read_text(encoding='utf8'))
        cls.text = (ROOT/'examples/ex_01.txt').read_text(encoding='utf-8-sig')
        cls.template = Template(ROOT/'templates/planning-template.json')
        cls.segments = review_segments(cls.text)
    def setUp(self):
        self.assertEqual(sha256(self.text.encode()).hexdigest(), self.data['source_digest'])
        self.candidate, report = inspect_candidate(self.template, ProjectState(), StructuredDraft.model_validate(self.data['draft']), Source(self.text), 0, len(self.text))
        self.assertFalse(report.issues, report.issues)
        self.draft = report.normalized
        self.assertEqual(self.template.export(self.candidate.state), self.data['saved_json'])
        self.accuracy = AccuracyVerdict.model_validate(self.data['accuracy'])
        self.audit = IssueAuditVerdict.model_validate(self.data['adjudicate'])
    def assessed(self, audit=None):
        return apply_assessments(audit or self.audit, self.accuracy, self.template, self.draft, self.candidate.state, self.segments)
    def test_recorded_confirmation_preserves_repair_permission(self):
        self.assertFalse(assessment_errors(self.audit, self.accuracy.issues, self.text, self.template, self.draft, self.candidate.state))
        result = self.assessed()
        self.assertFalse(result.valid)
        self.assertEqual(result.issues[0].targets, self.accuracy.issues[0].targets)
        plan = build_correction_plan(result,self.template,len(self.segments),self.draft,self.candidate.state,scoped=True)
        self.assertIn((LINK,'장비 자산번호','upsert'),plan.original_allowed)
    def test_wrong_current_reference_is_held(self):
        for claim in ('장비 대여 처리','FEAT-006','FEAT-999','FEAT-00','장비 목록','장비 목록 및 검색 / 가짜'):
            with self.subTest(claim=claim):
                audit = self.audit.model_copy(deep=True)
                audit.assessments[0].current_claim = claim
                self.assertFalse(self.assessed(audit).issues[0].targets)
    def test_public_id_remains_valid(self):
        audit = self.audit.model_copy(deep=True)
        audit.assessments[0].current_claim = 'FEAT-002'
        self.assertTrue(self.assessed(audit).issues[0].targets)
    def test_false_source_remains_held(self):
        audit = self.audit.model_copy(deep=True)
        audit.assessments[0].source_claim += ' / 원문에 없는 가짜 근거'
        self.assertFalse(self.assessed(audit).issues[0].targets)
    def test_repair_adds_only_missing_links(self):
        verdict = self.assessed()
        plan = build_correction_plan(verdict,self.template,len(self.segments),self.draft,self.candidate.state,scoped=True)
        patch = StructuredPatch(upsert=[StructuredField(path=LINK,local_key='장비 자산번호',feature_keys=['장비 대여 처리','장비 반납 처리'],quotes=[self.segments[32],self.segments[36]])])
        result = validate_semantic_correction(patch,template=self.template,base=ProjectState(),draft=self.draft,previous_state=self.candidate.state,verdict=verdict,plan=plan,source=Source(self.text),start=0,end=len(self.text),segments=self.segments,scoped=True,field_audit_required=True,revision=1,trace=None)
        self.assertFalse(result.errors,result.errors)
        expected = json.loads(json.dumps(self.data['saved_json']))
        row = next(r for r in expected['data_rules']['fields'] if r['name']=='장비 자산번호')
        self.assertEqual(row['related_features'],['FEAT-002'])
        row['related_features'] += ['FEAT-006','FEAT-007']
        self.assertEqual(self.template.export(result.candidate.state),expected)

    def test_wrong_row_location_is_held(self):
        from core.planning_schema import CoverageTarget
        audit = self.audit.model_copy(deep=True)
        rid = next(k for k,r in self.candidate.state.rows.items() if r.path=='data_rules.fields' and r.label=='실제 반납 일시')
        audit.assessments[0].locations = [CoverageTarget(path=LINK,item=rid)]
        self.assertFalse(self.assessed(audit).issues[0].targets)

    def test_ambiguous_reference_not_accepted(self):
        from core.planning_schema import Row
        from extraction.semantic_validator import _stored_claim_matches
        state=self.candidate.state.model_copy(deep=True)
        state.rows['R9999']=Row(path='release_scope.features',label='장비 목록 및 검색')
        state.public_ids['R9999']='FEAT-999'
        cells={k:v for k,v in state.cells.items() if k==LINK+'@R0062'}
        self.assertTrue(cells)
        self.assertFalse(_stored_claim_matches('장비 목록 및 검색',cells,state))
        self.assertTrue(_stored_claim_matches('FEAT-002',cells,state))

    def test_actual_initial_review_repair_and_final_review_flow(self):
        calls = []
        patch = StructuredPatch(upsert=[StructuredField(path=LINK,local_key='장비 자산번호',feature_keys=['장비 대여 처리','장비 반납 처리'],quotes=[self.segments[32],self.segments[36]])])
        def review(request):
            phase=request['review_phase']
            calls.append(phase)
            if phase=='recheck':
                return recheck_response(request)
            if request['verification_kind']=='final' and phase=='accuracy':
                # 최종 검토의 모델 응답은 모의한다. 실제 계약/근거/전체 재검증 코드는 실행한다.
                return AccuracyVerdict.model_validate({'valid':True,'issues':[],'missing_checks':[],
                        'field_audit':{'supported':list(range(len(request['current_draft']))),'problems':[],'uncertain':[]}})
            return {'coverage':CoverageVerdict,'accuracy':AccuracyVerdict,'adjudicate':IssueAuditVerdict}[phase].model_validate(self.data[phase])
        def correct(request):
            calls.append('correct')
            self.assertEqual([(t['path'],t['local_key'],t['action']) for t in request['repair_targets']],[(LINK,'장비 자산번호','upsert')])
            return patch
        model=SimpleNamespace(supports_scoped_semantic_review=True,supports_field_semantic_audit=True,structured_review=review,structured_correct=correct)
        processor=SimpleNamespace(model=model,template=self.template,fields=self.template.fields)
        payload={'source_text':self.text,'previous_context':'','fields':self.template.fields,'identities':IDENTITIES,'existing':self.template.export(ProjectState())}
        budget=RecoveryBudget()
        corrected,issues=review_and_repair(processor,ProjectState(),self.draft,self.candidate,Source(self.text),0,len(self.text),payload,budget,None)
        self.assertEqual(issues,[])
        self.assertEqual(calls,['coverage','accuracy','adjudicate','correct','recheck','coverage','accuracy'])
        expected=json.loads(json.dumps(self.data['saved_json']))
        next(r for r in expected['data_rules']['fields'] if r['name']=='장비 자산번호')['related_features']+=['FEAT-006','FEAT-007']
        self.assertEqual(self.template.export(corrected.state),expected)
        self.assertEqual(budget.remaining,4)
