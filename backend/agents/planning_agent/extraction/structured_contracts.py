# 구조화 추출·의미 검토·교정 결과에 사용하는 자료형과 오류 식별자를 정의한다.

from __future__ import annotations
from core.planning_schema import CoverageFact, CoverageTarget, SourceCoverage
from dataclasses import dataclass
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, StrictBool, StrictInt, StrictStr
from typing import Literal
import json
from hashlib import sha256


# LLM이 추출한 필드 하나의 구조 정의(경로, 값, 원문 인용, 기능 연결)
# `StructuredField`의 path · mode · local_key · value · quotes 필드와 검증 계약을 정의한다.
class StructuredField(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: StrictStr
    mode: Literal['set', 'append'] = 'set'
    local_key: StrictStr | None = None
    value: StrictStr | StrictBool | list[StrictStr] | None = None
    quotes: list[StrictStr] = Field(default_factory=list)
    feature_keys: list[StrictStr] = Field(default_factory=list)

# 초기 추출 결과 전체를 여러 StructuredField의 목록으로 보관
# `StructuredDraft`의 fields 필드와 검증 계약을 정의한다.
class StructuredDraft(BaseModel):
    model_config = ConfigDict(extra='forbid')
    fields: list[StructuredField]
    _form_completion_preserved: bool = PrivateAttr(default=False)

# 수정 결과에서 제거할 대상을 필드 경로와 임시 행 키로 지정
# `StructuredPatchTarget`의 path · local_key 필드와 검증 계약을 정의한다.
class StructuredPatchTarget(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: StrictStr
    local_key: StrictStr | None = None

# 기존 초안을 부분 수정할 때 삭제 목록과 추가/수정 목록을 나눠 저장
# `StructuredPatch`의 remove · upsert 필드와 검증 계약을 정의한다.
class StructuredPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    remove: list[StructuredPatchTarget] = Field(default_factory=list)
    upsert: list[StructuredField] = Field(default_factory=list)

# 의미 검토는 실제 오류와 그 오류에 필요한 변경 대상만 기록한다.
# `SemanticTarget`의 action 필드와 검증 계약을 정의한다.
class SemanticTarget(StructuredPatchTarget):
    action: Literal['upsert', 'remove']

# `SemanticIssue`의 kind · description · source_indices · targets · _held_targets 필드와 검증 계약을 정의한다.
class SemanticIssue(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['missing', 'unsupported', 'distorted', 'classification', 'relation', 'regression']
    description: StrictStr
    source_indices: list[StrictInt] = Field(default_factory=list)
    targets: list[SemanticTarget] = Field(default_factory=list)
    # 내부 메타데이터는 모델 응답 계약/최종 JSON에 노출하지 않는다.
    # 보류 시 쓰기 권한만 없애고 검토 위치와 최초 식별자는 유지한다.
    _held_targets: tuple[SemanticTarget, ...] = PrivateAttr(default=())
    _stable_id: str | None = PrivateAttr(default=None)
    _original_description: str | None = PrivateAttr(default=None)
    # 새 행의 이름이 독립 근거로 직접 입증된 경우의 값 제한. 모델 계약에는 노출하지 않는다.
    _grounded_identity_targets: tuple[tuple[str, str], ...] = PrivateAttr(default=())
    # Internal provenance only: a missing completion condition certified by the independent auditor.
    _completion_gap: bool = PrivateAttr(default=False)
    # Source inventory and coverage receipt already verified by CompletionAuditor.
    # Per-review provenance only; never accepted from a model or persisted in JSON.
    _completion_fact: dict | None = PrivateAttr(default=None)
    # A supported recheck repeated a source/target scope that still has a certified unresolved gap.
    # These are NOT equivalent issue IDs, and neither issue is removed or considered resolved.
    _pending_completion_overlap: tuple[str, ...] = PrivateAttr(default=())

# `StructuredVerdict`의 valid · issues 필드와 검증 계약을 정의한다.
class StructuredVerdict(BaseModel):
    model_config = ConfigDict(extra='forbid')
    valid: StrictBool
    issues: list[SemanticIssue]
    # Internal, candidate-bound receipt for mixed partial progress; not a model field.
    _completion_progress_proof: tuple[tuple[str, ...], StructuredDraft, StructuredDraft, frozenset[tuple[str, str | None]]] | None = PrivateAttr(default=None)
    # Final audit snapshot: source, candidate, unresolved findings, and whether
    # the general review passed before the independent completion audit.
    _final_completion_proof: tuple[tuple[str, ...], StructuredDraft, tuple[SemanticIssue, ...], bool] | None = PrivateAttr(default=None)

# 하나의 식별 기준으로 사용
Key = tuple[str, str | None]

# 데이터만 저장하는 클래스를 정의, 생성 뒤 값을 변경하지 못하게 함
# 초안 검사에서 발견한 문제 하나를 오류 메시지와 대상 필드로 기록
# `DraftProblem`의 message · targets 필드와 검증 계약을 정의한다.
@dataclass(frozen=True)
class DraftProblem:
    message: str
    targets: tuple[Key, ...]

# 정규화 결과와 오류 목록을 한 번에 관리하는 검사 보고서
# 이 구성 요소에서 사용하는 데이터/동작을 다음 코드에서 정의
# `DraftInspection`의 normalized · problems · conversions 필드와 검증 계약을 정의한다.
@dataclass
class DraftInspection:
    normalized: StructuredDraft
    problems: list[DraftProblem]
    conversions: list[dict]

    # 문제 목록에서 중복된 오류 문구를 제거해 반환
    # 현재 후보 검사에서 발견한 구조 오류 목록을 반환한다.
    @property
    def issues(self):
        return list(dict.fromkeys(p.message for p in self.problems))

    # 이 구성 요소에서 사용하는 데이터/동작을 다음 코드에서 정의
    # 구조 오류가 실제로 지목한 필드·행 대상만 수집한다.
    @property
    def targets(self):
        return set(k for p in self.problems for k in p.targets)

    # 동일한 문제가 여러 번 등록되지 않도록 확인한 뒤 보고서에 추가
    # 대상 위치와 함께 후보 검사 오류를 추가한다.
    def add(self, message, targets=()):
        problem = DraftProblem(message, tuple(dict.fromkeys(targets)))
        if problem not in self.problems:
            self.problems.append(problem)

# `FieldProblemReceipt`의 field_index · issue_indices 필드와 검증 계약을 정의한다.
class FieldProblemReceipt(BaseModel):
    model_config = ConfigDict(extra='forbid')
    field_index: StrictInt
    issue_indices: list[StrictInt]

# `FieldUncertainty`의 field_index · reason 필드와 검증 계약을 정의한다.
class FieldUncertainty(BaseModel):
    model_config = ConfigDict(extra='forbid')
    field_index: StrictInt
    reason: StrictStr

# `FieldAudit`의 supported · problems · uncertain 필드와 검증 계약을 정의한다.
class FieldAudit(BaseModel):
    # 번호만 모아 응답 길이를 제한한다. 모든 실제 필드는 한 상태에만 속한다.
    model_config = ConfigDict(extra='forbid')
    supported: list[StrictInt]
    problems: list[FieldProblemReceipt]
    uncertain: list[FieldUncertainty]


# `AuditedFact`의 issue_indices 필드와 검증 계약을 정의한다.
class AuditedFact(CoverageFact):
    # 누락 사실은 같은 응답의 실제 오류 번호에 연결한다. 한 문장에 여러 사실을 허용한다.
    issue_indices: list[StrictInt]

# `AuditedCoverage`의 facts 필드와 검증 계약을 정의한다.
class AuditedCoverage(SourceCoverage):
    facts: list[AuditedFact]

# `CoverageVerdict`의 coverage · field_audit 필드와 검증 계약을 정의한다.
class CoverageVerdict(StructuredVerdict):
    coverage: list[AuditedCoverage]
    # combined 검토에서만 사용한다. 분리 coverage 호출에서는 null이다.
    field_audit: FieldAudit | None = None

# 완전성 검토의 외부 응답 계약: 원문별 사실에 누락 교정 대상을 직접 붙인다.
# 오류 번호, valid 및 내부 참조 변환은 Python에서 관리한다.
# `CoverageReadFact`의 description · disposition · read_refs · reason · missing_targets 필드와 검증 계약을 정의한다.
class CoverageReadFact(BaseModel):
    model_config = ConfigDict(extra='forbid')
    description: StrictStr
    disposition: Literal['represented', 'not_requirement', 'undecided', 'unresolved']
    read_refs: list[StrictStr]
    reason: StrictStr
    missing_targets: list[SemanticTarget]

# `CoverageReadEntry`의 source_ref · facts 필드와 검증 계약을 정의한다.
class CoverageReadEntry(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source_ref: StrictInt
    facts: list[CoverageReadFact]

# `CoverageReadResponse`의 coverage 필드와 검증 계약을 정의한다.
class CoverageReadResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')
    coverage: list[CoverageReadEntry]

# `MissingCheck`의 issue_id · status · locations · reason 필드와 검증 계약을 정의한다.
class MissingCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    issue_id: StrictStr
    status: Literal['confirmed', 'represented', 'uncertain']
    locations: list[CoverageTarget]
    reason: StrictStr

# `AccuracyVerdict`의 missing_checks · field_audit 필드와 검증 계약을 정의한다.
class AccuracyVerdict(StructuredVerdict):
    missing_checks: list[MissingCheck]
    field_audit: FieldAudit | None = None

# `PriorIssueCheck`의 issue_id · status · locations · reason 필드와 검증 계약을 정의한다.
class PriorIssueCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    issue_id: StrictStr
    status: Literal['resolved', 'unresolved', 'false_positive']
    locations: list[CoverageTarget]
    reason: StrictStr

# `ChangeCheck`의 status · source_indices · reason 필드와 검증 계약을 정의한다.
class ChangeCheck(StructuredPatchTarget):
    status: Literal['supported', 'unsupported', 'uncertain']
    source_indices: list[StrictInt]
    reason: StrictStr

# `RecheckVerdict`의 issue_checks · change_checks 필드와 검증 계약을 정의한다.
class RecheckVerdict(StructuredVerdict):
    issue_checks: list[PriorIssueCheck]
    change_checks: list[ChangeCheck]

# 선언된 실제 읽기 위치의 현재값을 증명하며 빈 값은 빈 필드로 명시한다.
class CurrentEvidence(CoverageTarget):
    quote: StrictStr | None

# 모델 응답 스키마에 쓰이는 기존 설명값은 실행 메타데이터로 유지한다.
CurrentEvidence.__doc__ = 'Exact current value at a declared read location; null denotes an empty leaf.'


# `IssueAssessment`의 issue_id · decision · basis · source_indices · current_claim 필드와 검증 계약을 정의한다.
class IssueAssessment(BaseModel):
    model_config = ConfigDict(extra='forbid')
    issue_id: StrictStr
    decision: Literal['confirmed', 'rejected', 'uncertain']
    basis: Literal['explicit', 'entailed', 'absence', 'partial', 'unclear']
    source_indices: list[StrictInt]
    current_claim: StrictStr
    current_evidence: list[CurrentEvidence] = Field(default_factory=list)
    source_claim: StrictStr
    locations: list[CoverageTarget]
    reason: StrictStr

# `IssueAuditVerdict`의 assessments 필드와 검증 계약을 정의한다.
class IssueAuditVerdict(BaseModel):
    model_config = ConfigDict(extra='forbid')
    assessments: list[IssueAssessment]


# 오류 위치는 읽기/해결 판정에만 사용한다. 쓰기 권한은 기존 targets만 사용한다.
# 의미 오류에 연결된 실제 대상 위치를 수집한다.
def issue_locations(issue):
    return issue._held_targets or tuple(issue.targets)


# 의미 오류의 종류·대상·근거를 비교할 키를 만든다.
def semantic_issue_key(issue):
    targets = tuple(sorted({(t.path, t.local_key, t.action) for t in issue_locations(issue)}, key=repr))
    return (issue.kind, tuple(sorted(set(issue.source_indices))), targets or (issue._original_description or issue.description).strip())


# 구조화된 오류 내용에서 안정적인 오류 식별자를 만든다.
def issue_id(issue):
    if issue._stable_id:
        return issue._stable_id
    # 설명이 다른 독립 사실을 동일 필드라는 이유만으로 하나로 합치지 않는다.
    payload = json.dumps([semantic_issue_key(issue), (issue._original_description or issue.description).strip()], ensure_ascii=False, sort_keys=True)
    return 'SI-' + sha256(payload.encode('utf-8')).hexdigest()[:16]


# 해결되지 않은 오류를 다음 검토에도 유지한다.
def hold_issue(issue, reason):
    result = issue.model_copy(deep=True)
    result._stable_id = issue_id(issue)
    result._held_targets = tuple(t.model_copy(deep=True) for t in issue_locations(issue))
    result._original_description = issue._original_description or issue.description
    result.targets = []
    result.description = result._original_description + ' (' + reason + ')'
    return result


# 검토 오류를 식별자와 대상이 있는 레코드로 구성한다.
def issue_records(issues):
    # 보류 위치는 읽기 전용임을 별도 명시한다. targets는 여전히 교정 권한만 뜻한다.
    records = []
    for i in unique_issues(issues):
        record = dict(issue_id=issue_id(i), **i.model_dump(mode='json'))
        if i._held_targets:
            record['read_only_locations'] = [dict(path=t.path, local_key=t.local_key) for t in i._held_targets]
        records.append(record)
    return records


# 내용이 완전히 같은 오류만 제거하고 서로 다른 판정은 유지한다.
def unique_issues(issues):
    unique = {}
    for i in issues:
        key = issue_id(i)
        # 동일 오류의 재등장만으로 독립 판단에서 차단한 쓰기 권한을 되살리지 않는다.
        if key not in unique or i._held_targets:
            unique[key] = i
    return list(unique.values())
