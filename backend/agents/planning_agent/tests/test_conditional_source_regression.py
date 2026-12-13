# 실제 기록 응답으로 조건부 필수 처리의 회귀를 검사하며 운영 코드에 사례별 규칙을 넣지 않는다.
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
import pytest
from core.planning_logic import review_segments, locate
from core.planning_schema import IDENTITIES, Row, Cell, Evidence, Target, CoverageTarget
from extraction.structured_contracts import StructuredDraft, CoverageVerdict, AccuracyVerdict, issue_id
from extraction.semantic_evidence import preserve_conditional_data_purpose, conditional_required_text_location, _required_statement, Entry
from extraction.semantic_references import candidate_aliases, read_source_indices
from extraction.semantic_reviewer import normalize_conditional_accuracy_receipts, combine_reviews, request_semantic_coverage, accuracy_errors

ROOT = Path(__file__).resolve().parents[1]
CASES = json.loads((ROOT/'tests/fixtures/conditional_source_regression.json').read_text(encoding='utf8'))
DATA = 'data_rules.fields'

@pytest.fixture(params=CASES[:2], ids=lambda c:c['name'])
def failure(request):return request.param

def projection(draft, text):
    # Isolated state fixture: use real contract objects and the recorded original row order.
    rows, ids, keys, cells = {}, {}, {}, {}
    for f in draft.fields:
        parent, _, leaf = f.path.rpartition('.')
        if parent in IDENTITIES and leaf == IDENTITIES[parent] and f.local_key:
            rid = f'R{len(rows)+1:04d}'
            keys[parent,f.local_key] = rid
            rows[rid] = Row(path=parent,label=f.value)
            if parent == 'release_scope.features':ids[rid] = f'FEAT-{len(ids)+1:03d}'
    for f in draft.fields:
        parent = f.path.rpartition('.')[0]
        rid = keys.get((parent,f.local_key))
        ev = []
        for q in f.quotes:
            span = locate(text,q)
            if span:
                a,b=span;ev.append(Evidence(source='recorded',digest=sha256(text.encode()).hexdigest(),start=a,end=b,quote=text[a:b]))
        val=f.value
        if f.feature_keys:val=[ids.get(keys.get(('release_scope.features',k)),k) for k in f.feature_keys]
        cells[Target(path=f.path,item=rid).key()]=Cell(value=val,evidence=ev)
    template=SimpleNamespace(rows=set(IDENTITIES),fields={f.path:'text' for f in draft.fields}|{DATA+'.required':'bool'})
    return template,SimpleNamespace(rows=rows,cells=cells,public_ids=ids)

def setup_case(case):
    text=case['source'];segments=review_segments(text)
    assert sha256(text.encode()).hexdigest()==case['source_sha256']
    before=StructuredDraft.model_validate(case['draft'])
    after=preserve_conditional_data_purpose(before,text,segments)
    return text,segments,before,after

@pytest.mark.parametrize('case',CASES,ids=lambda c:c['name'])
def test_recorded_source_preservation(case):
    text,segments,before,after=setup_case(case)
    changed=[(a,b) for a,b in zip(before.fields,after.fields) if a!=b]
    assert len(after.fields)==len(before.fields)
    assert len(changed)==(0 if case['name']=='OFFICE04' else 4)
    assert all(a.path==b.path==DATA+'.purpose' and a.local_key==b.local_key and b.value.startswith(a.value) for a,b in changed)
    assert preserve_conditional_data_purpose(after,text,segments)==after
    assert before==StructuredDraft.model_validate(case['draft'])
    for a,b in changed:
        assert any(q.startswith('필수 여부:') and '상태에서 필수' in q and q.split(':',1)[1].strip() in b.value for q in b.quotes)

@pytest.mark.parametrize('value,expected',[
    ('반려 시 필수',True),('결제 완료 또는 환불 대기 상태에서 필수',True),('제출 후 필수',True),('확인할 때 선택',True),('필수',False),('선택',False),('미정',False),('모든 상태에서 필수',False),('항상 필수',False),('',False),('처리 중 상태에서 필수가 아님',False),('작업 시 필수 여부 미정',False)])
def test_qualified_statement(value,expected):
    assert bool(_required_statement(Entry('필수 여부',value,0))) is expected

def test_recorded_receipts(failure):
    text,segments,before,after=setup_case(failure)
    template,state=projection(after,text)
    coverage=CoverageVerdict.model_validate(failure['coverage']); accuracy=AccuracyVerdict.model_validate(failure['accuracy'])
    assert len(coverage.issues)==4
    normalized=normalize_conditional_accuracy_receipts(accuracy,coverage,text,template,after,state)
    checks={c.issue_id:c for c in normalized.missing_checks}
    for issue in coverage.issues:
        direct=conditional_required_text_location(issue,text,segments,template,after,state)
        assert direct is not None
        assert checks[issue_id(issue)].locations==[direct]
        assert set(issue.source_indices)<=read_source_indices([direct],template,state,candidate_aliases(after,state),segments)
    assert normalized.field_audit==accuracy.field_audit
    assert not accuracy_errors(normalized,coverage,text,template,after,state)
    unproven={issue_id(i) for i in coverage.issues if not set(i.source_indices).intersection(
        read_source_indices(checks[issue_id(i)].locations,template,state,candidate_aliases(after,state),segments))}
    assert not unproven
    assert combine_reviews(coverage,normalized,unproven_represented=unproven).valid
    assert accuracy==AccuracyVerdict.model_validate(failure['accuracy'])

@pytest.mark.parametrize('fault',['missing_value','wrong_value','missing_evidence','wrong_ref','wrong_path','wrong_row','true','false'])
def test_direct_proof_rejects_unsafe_change(failure,fault):
    text,segments,before,after=setup_case(failure)
    template,state=projection(after,text)
    issue=CoverageVerdict.model_validate(failure['coverage']).issues[0]
    loc=conditional_required_text_location(issue,text,segments,template,after,state)
    assert loc is not None
    cell=state.cells[Target(path=loc.path,item=loc.item).key()]
    if fault=='missing_value':cell.value=None
    elif fault=='wrong_value':cell.value='다른 조건에서 필수.'
    elif fault=='missing_evidence':cell.evidence=[]
    elif fault=='wrong_ref':issue.source_indices=[0]
    elif fault=='wrong_path':issue.targets[0].path=DATA+'.source'
    elif fault=='wrong_row':issue.targets[0].local_key='nonexistent'
    else:state.cells[Target(path=DATA+'.required',item=loc.item).key()]=Cell(value=fault=='true',evidence=[])
    assert conditional_required_text_location(issue,text,segments,template,after,state) is None

@pytest.mark.parametrize('status',['confirmed','uncertain'])
def test_conflicting_verdict_remains_unresolved(failure,status):
    text,segments,before,after=setup_case(failure)
    template,state=projection(after,text)
    coverage=CoverageVerdict.model_validate(failure['coverage']); accuracy=AccuracyVerdict.model_validate(failure['accuracy'])
    accuracy.missing_checks[0].status=status;accuracy.missing_checks[0].locations=[]
    result=normalize_conditional_accuracy_receipts(accuracy,coverage,text,template,after,state)
    assert result.missing_checks[0].status==status
    assert not combine_reviews(coverage,result).valid

@pytest.mark.parametrize('wrong_path',['unknown.path','data_rules.fields.purpose'])
def test_wrong_receipt_not_repaired(failure,wrong_path):
    text,segments,before,after=setup_case(failure);template,state=projection(after,text)
    coverage=CoverageVerdict.model_validate(failure['coverage']); accuracy=AccuracyVerdict.model_validate(failure['accuracy'])
    accuracy.missing_checks[0].locations=[CoverageTarget(path=wrong_path,item='invalid-row')]
    result=normalize_conditional_accuracy_receipts(accuracy,coverage,text,template,after,state)
    assert result.missing_checks[0].locations==accuracy.missing_checks[0].locations

@pytest.mark.parametrize('full',[False,True])
def test_retry_feedback_preserves_payload(failure,full):
    text= failure['source'];segments=review_segments(text);refs=list(range(len(segments))) if full else failure['retry_refs']
    payload={'source_text':text,'source_segments':[{'index':i,'text':s} for i,s in enumerate(segments)],'candidate_json':{'sentinel':'unchanged'},'current_draft':failure['draft'],'recovery_feedback':{'previous_response':failure['prior']},'retry_source_refs':refs}
    original=deepcopy(payload); captured=[]
    def request(wire,prompt,contract,review=False):
        captured.append(deepcopy(wire));return contract.model_validate({'coverage':[]})
    request_semantic_coverage(request,payload)
    assert payload==original
    wire=captured[0]
    assert all(wire[k]==original[k] for k in original if k!='recovery_feedback')
    prior=wire['recovery_feedback']['previous_response'];old=original['recovery_feedback']['previous_response']
    assert prior['issues']==old['issues']
    assert prior['coverage']==(old['coverage'] if full else [e for e in old['coverage'] if e['source_ref'] in refs])


def test_distinct_accuracy_error_is_not_discarded(failure):
    text,segments,before,after=setup_case(failure);template,state=projection(after,text)
    coverage=CoverageVerdict.model_validate(failure['coverage']);accuracy=AccuracyVerdict.model_validate(failure['accuracy'])
    other=coverage.issues[0].model_copy(update={'kind':'distorted','description':'Independent semantic problem'})
    accuracy.issues=[other];accuracy.valid=False
    normalized=normalize_conditional_accuracy_receipts(accuracy,coverage,text,template,after,state)
    result=combine_reviews(coverage,normalized)
    assert not result.valid and result.issues==[other]


def test_actual_candidate_integration(failure):
    # Runs with the complete Planning Agent repository; not a mock of the storage pipeline.
    from core.planning_logic import Source
    from core.planning_schema import ProjectState, Template
    from extraction.structured_candidate import inspect_candidate
    text,segments,before,after=setup_case(failure)
    template=Template(ROOT/'templates/planning-template.json')
    source=Source(text=text,name='recorded.txt')
    candidate,report=inspect_candidate(template,ProjectState(),after,source,0,len(text))
    assert not report.problems,report.issues
    coverage=CoverageVerdict.model_validate(failure['coverage'])
    for issue in coverage.issues:
        direct=conditional_required_text_location(issue,text,segments,template,report.normalized,candidate.state)
        assert direct is not None


@pytest.mark.parametrize('case', CASES, ids=lambda c: c['name'])
def test_recorded_initial_ingest(case):
    # 실제 추출·검토 기록을 최초 분석 흐름에서 재생한다.
    from core.model_runtime import RecoveryBudget
    from core.planning_logic import Source
    from core.planning_schema import LABELS, SYSTEM_OWNED_PATHS, ProjectState, Template
    from extraction.form_completion import preserve_form_completion
    from extraction.structured_initial import ingest_initial

    text, segments, before, expected = setup_case(case)
    template = Template(ROOT / 'templates/planning-template.json')
    source = Source(text=text, name='recorded.txt')
    calls = []
    retry_refs = case.get('retry_refs', [])

    class RecordedModel:
        supports_scoped_semantic_review = True
        supports_field_semantic_audit = True
        supports_separate_review_recovery = True
        supports_completion_coverage = True
        preserve_form_completion_blocks = True
        supports_partitioned_initial = True
        supports_explicit_form_links = True

        def structured_extract(self, payload):
            calls.append('extract_' + payload['extraction_part'])
            draft = StructuredDraft.model_validate({'fields': [
                f for f in case['draft']['fields'] if f['path'] in payload['fields']]})
            return preserve_form_completion(draft, payload)

        def structured_review(self, payload):
            phase = payload['review_phase']
            calls.append(phase)
            if phase == 'accuracy':
                return AccuracyVerdict.model_validate(case['accuracy'])
            assert phase == 'coverage', phase
            if calls.count('coverage') == 1 and retry_refs:
                return CoverageVerdict.model_validate(case['prior'])
            if retry_refs:
                assert payload['retry_source_refs'] == retry_refs
                # This subset matches the recorded retry response, with no missing issues.
                entries = [e for e in case['coverage']['coverage'] if e['source_ref'] in retry_refs]
                assert all(not f['issue_indices'] for e in entries for f in e['facts'])
                return CoverageVerdict(valid=True, issues=[], coverage=entries)
            return CoverageVerdict.model_validate(case['coverage'])

    base = ProjectState(initial_input_status='accepted', initial_analysis_status='pending',
                        initial_document_id='DOC-000001', initial_document_digest=source.digest,
                        initial_template_version='1.0', initial_registered_at='2026-12-10T00:00:00+00:00')
    fields = {path: {'type': kind, 'label': LABELS[path]} for path, kind in template.fields.items()
              if path not in SYSTEM_OWNED_PATHS}
    budget = RecoveryBudget()
    events = []
    result = ingest_initial(SimpleNamespace(model=RecordedModel(), template=template, fields=fields),
                            base, text, source.name, budget=budget,
                            trace=lambda event, data: events.append((event, data)))
    assert result.source_review_verified and not result.review_blocked and not result.reviews
    assert source.digest in result.state.documents and not base.cells
    assert calls == ['extract_core', 'extract_dependent', 'coverage'] + (['coverage'] if retry_refs else []) + ['accuracy']
    assert budget.remaining == 5 and budget.review_remaining == (2 if retry_refs else 3)
    assert any(event == 'formal_completion_blocks_verified' and data['feature_count'] == 7
               and data['criterion_count'] == 14 for event, data in events)
    actual_rows = {row['name']: row for row in template.export(result.state)['data_rules']['fields']}
    expected_names = {f.local_key: f.value for f in expected.fields if f.path == DATA + '.name'}
    for field in expected.fields:
        if field.path == DATA + '.purpose':
            assert actual_rows[expected_names[field.local_key]]['purpose'] == field.value
    preserved = [data['paths'] for event, data in events if event == 'formal_policy_fields_preserved']
    assert preserved == ([[DATA + '.purpose'] * 4] if retry_refs else [])


@pytest.mark.parametrize('condition', ['완료 처리 시 필수', '결제 완료 또는 취소 완료 상태에서 필수', '회수 후 선택'])
@pytest.mark.parametrize('newline', ['\n', '\r\n'])
@pytest.mark.parametrize('prior_quote', [False, True])
def test_conditional_primary_evidence_preserves_original_data_row(condition, newline, prior_quote):
    # 조건 표현이 확장돼도 기존 데이터 행의 근거 계약을 보존하는지 검사한다.
    from tests.test_initial_registration import filled
    from extraction.structured_contracts import StructuredField
    from core.planning_logic import Source, source_evidence
    text = filled().replace('데이터 항목: 신청 사유', '데이터 항목: 처리 시각', 1)
    text = text.replace('용도: ', '용도: 처리 시각 기록', 1)
    text = text.replace('필수 여부: 선택', '필수 여부: ' + condition, 1)
    text = newline.join(text.splitlines())
    segments = review_segments(text)
    purpose = StructuredField(path=DATA + '.purpose', local_key='date', value='처리 시각 기록',
                              quotes=['용도: 처리 시각 기록'] if prior_quote else [])
    draft = StructuredDraft(fields=[StructuredField(path=DATA + '.name', local_key='date', value='처리 시각'), purpose])
    original = draft.model_copy(deep=True)
    after = preserve_conditional_data_purpose(draft, text, segments)
    field = after.fields[1]
    assert field.value == '처리 시각 기록. ' + condition + '.'
    assert field.quotes[:len(purpose.quotes)] == purpose.quotes
    row = field.quotes[len(purpose.quotes)]
    assert row.startswith('데이터 항목: 처리 시각' + newline)
    assert row.endswith('필수 여부: ' + condition)
    assert field.quotes[-1] == '필수 여부: ' + condition
    evidence = source_evidence(Source(text=text, name='test.txt'), 0, len(text), field.quotes)
    assert evidence[len(purpose.quotes)].start == text.index(row)
    assert evidence[len(purpose.quotes)].quote == row
    assert after.fields[0] == draft.fields[0] and len(after.fields) == len(draft.fields)
    assert draft == original
    assert preserve_conditional_data_purpose(after, text, segments) is after


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
def test_identical_conditional_lines_keep_separate_row_evidence(newline):
    # 같은 조건이 반복돼도 다른 행의 근거로 연결되지 않는지 검사한다.
    from tests.test_initial_registration import filled
    from extraction.structured_contracts import StructuredField
    from core.planning_logic import Source, source_evidence
    text = filled().replace('필수 여부: 선택', '필수 여부: 승인 시 필수', 1)
    text = text.replace('저장 및 관리 규칙:', '데이터 항목: 승인 시각\n용도: 승인 시각 기록\n출처: 서버\n형식·구조: 날짜와 시각\n필수 여부: 승인 시 필수\n관련 기능: 신청\n\n저장 및 관리 규칙:', 1)
    text = newline.join(text.splitlines())
    segments = review_segments(text)
    draft = StructuredDraft(fields=[
        StructuredField(path=DATA + '.name', local_key='reason', value='신청 사유'),
        StructuredField(path=DATA + '.purpose', local_key='reason', value='신청 이유 기록'),
        StructuredField(path=DATA + '.name', local_key='date', value='승인 시각'),
        StructuredField(path=DATA + '.purpose', local_key='date', value='승인 시각 기록'),
    ])
    result = preserve_conditional_data_purpose(draft, text, segments)
    for field, name in zip(result.fields[1::2], ['신청 사유', '승인 시각']):
        assert field.value.endswith('승인 시 필수.')
        assert len(field.quotes) == 1
        row = field.quotes[0]
        assert row.startswith('데이터 항목: ' + name + newline)
        assert row.endswith('필수 여부: 승인 시 필수')
        evidence = source_evidence(Source(text=text, name='test.txt'), 0, len(text), field.quotes)
        assert evidence[0].start == text.index('데이터 항목: ' + name)
        assert evidence[0].quote == row
    assert preserve_conditional_data_purpose(result, text, segments) is result
