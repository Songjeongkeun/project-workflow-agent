from types import SimpleNamespace
import pytest
from core.planning_schema import ProjectState, Row, Cell
from extraction.structured_contracts import CurrentEvidence
from extraction.semantic_validator import _structured_completion_claim_matches

PATH='release_scope.features.done_criteria'
VALUES=['반납 완료 처리 시 실제 반납 완료 일시가 시스템에 기록된다.',
        '이미 반납 완료된 신청을 다시 처리해도 기존 완료 일시와 상태가 유지되고 이미 처리됐다고 안내된다.']

@pytest.mark.parametrize('fault',[None,'wrong_quote','wrong_row','wrong_path','duplicate','missing_target','null'])
def test_recorded_two_criteria_receipts(fault):
    state=ProjectState(rows={'R0005':Row(path='release_scope.features',label='반납 확인')})
    key=PATH+'@R0005';cell=Cell(value=VALUES,evidence=[])
    targets={key:cell};located={key:cell}
    proofs=[CurrentEvidence(path=PATH,item='R0005',quote=q) for q in VALUES]
    if fault=='wrong_quote':proofs[1].quote='존재하지 않는 기준'
    if fault=='wrong_row':proofs[1].item='R9999'
    if fault=='wrong_path':proofs[1].path='release_scope.features.behavior_and_value'
    if fault=='duplicate':proofs.append(proofs[0].model_copy())
    if fault=='missing_target':targets[PATH+'@R0006']=cell
    if fault=='null':proofs[1].quote=None
    assert _structured_completion_claim_matches(proofs,targets,located,state,{}) is (fault is None)
