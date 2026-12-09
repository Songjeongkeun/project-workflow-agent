# 프로젝트 상태·질문·제안·검토 결과의 자료형과 ID·참조·상태 전이 검증을 정의한다.

# 요구사항 Agent의 데이터 모델, 출력 템플릿, 저장 전후 무결성 검사 정의

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import json
import re
import unicodedata
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, StrictBool, StrictInt, StrictStr

Value = StrictStr | StrictBool | list[StrictStr] | None
REVIEW_VERSION = '18.80'
# 허용한 작업
Action = Literal['record', 'extend', 'replace', 'clear', 'remove_item', 'question', 'clarify', 'answer',]

# 한 번의 추출/수정 명령. action, 대상 경로, 값, 인용 및 질문 답변 참조를 보관
# `Proposal`의 _reviewed_text · _reviewed_list · _prior_evidence · _semantic_binding · action 필드와 검증 계약을 정의한다.
class Proposal(BaseModel):
    model_config = ConfigDict(extra='forbid')
    _reviewed_text: str | None = PrivateAttr(default=None)
    _reviewed_list: bool = PrivateAttr(default=False)
    _prior_evidence: list['Evidence'] = PrivateAttr(default_factory=list)
    _semantic_binding: bool = PrivateAttr(default=False)

    action: Action
    path: str | None = None
    item: str | None = None
    value: StrictBool | list[StrictStr] | None = None
    quotes: list[str] = Field(default_factory=list)
    question: str | None = None
    reply_to: str | None = None
    choice: int | None = None
    previous_text: str | None = None
    evidence_refs: list[str] = Field(default_factory=list)

# 여러 Proposal을 담는 모델 응답 컨테이너
# `Extraction`의 operations 필드와 검증 계약을 정의한다.
class Extraction(BaseModel):
    model_config = ConfigDict(extra='forbid')

    operations: list[Proposal]

# 원문 재검토에서 확인한 기능명 및 근거/작업 인덱스 보관
# `FeatureReview`의 operation_index · item · quotes 필드와 검증 계약을 정의한다.
class FeatureReview(BaseModel):
    model_config = ConfigDict(extra='forbid')

    operation_index: StrictInt | None
    item: StrictStr
    quotes: list[StrictStr]

# 예외 조건/시스템 처리/사용자 안내/복구 방법을 구분한 검토 결과
# `ExceptionReview`의 condition · system_response · user_guidance · recovery 필드와 검증 계약을 정의한다.
class ExceptionReview(BaseModel):
    model_config = ConfigDict(extra='forbid')

    condition: StrictStr
    system_response: StrictStr | None
    user_guidance: StrictStr | None
    recovery: StrictStr | None

# 원문 재검토로 확인한 필드/행/값 및 근거를 표현
# `ReviewedRecord`의 path · item · value · quotes · source_refs 필드와 검증 계약을 정의한다.
class ReviewedRecord(BaseModel):
    model_config = ConfigDict(extra='forbid')

    path: StrictStr
    item: StrictStr | None
    value: Value
    quotes: list[StrictStr]
    source_refs: list[StrictInt] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)

# 특정 작업 인덱스들에 적용할 정정된 기록 묶음
# `DraftCorrection`의 operation_indices · records 필드와 검증 계약을 정의한다.
class DraftCorrection(BaseModel):
    model_config = ConfigDict(extra='forbid')

    operation_indices: list[StrictInt]
    records: list[ReviewedRecord]

# 기능/관계의 의미적 연결이 원문 어디에서 확인됐는지 표시
# `SemanticBinding`의 operation_index · quotes · source_refs · reason 필드와 검증 계약을 정의한다.
class SemanticBinding(BaseModel):
    model_config = ConfigDict(extra='forbid')
    operation_index: StrictInt
    quotes: list[StrictStr] = Field(default_factory=list)
    source_refs: list[StrictInt] = Field(default_factory=list)
    reason: StrictStr

# 원문 사실이 매핑된 요구사항 경로, 행 지정
# `CoverageTarget`의 path · item 필드와 검증 계약을 정의한다.
class CoverageTarget(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: StrictStr
    item: StrictStr | None = None

# 검증 실패의 발생 단계, 오류 코드, 대상, 재시도 가능 여부 기록
# `RecoveryIssue`의 stage · code · target · retryable · detail 필드와 검증 계약을 정의한다.
class RecoveryIssue(BaseModel):
    model_config = ConfigDict(extra='forbid')
    stage: str
    code: str
    target: str | None = None
    retryable: bool = True
    detail: str = ''

# 원문의 한 사실이 반영/제외/미정/미해결 중 어디에 해당하는지 기록
# `CoverageFact`의 description · disposition · targets · reason 필드와 검증 계약을 정의한다.
class CoverageFact(BaseModel):
    model_config = ConfigDict(extra='forbid')
    description: StrictStr
    disposition: Literal['represented', 'not_requirement', 'undecided', 'unresolved']
    targets: list[CoverageTarget] = Field(default_factory=list)
    reason: StrictStr = ''

# 원문 문장 번호별 CoverageFact 묶음
# `SourceCoverage`의 source_ref · facts 필드와 검증 계약을 정의한다.
class SourceCoverage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source_ref: StrictInt
    facts: list[CoverageFact]

# 데이터 필드별 기재/누락/삭제/불확실 판정, 근거
# `DataFieldCheck`의 field · status · value · quotes · source_refs 필드와 검증 계약을 정의한다.
class DataFieldCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    field: StrictStr
    status: Literal['stated', 'not_stated', 'cleared', 'uncertain']
    value: Value
    quotes: list[StrictStr] = Field(default_factory=list)
    source_refs: list[StrictInt] = Field(default_factory=list)
    reason: StrictStr

# 데이터 항목 하나에 대한 여러 필드별 검토 결과
# `DataItemReview`의 item · checks 필드와 검증 계약을 정의한다.
class DataItemReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    item: StrictStr
    checks: list[DataFieldCheck]

# 목록 요소가 보존/삭제/근거 없음 중 무엇인지 원소 단위로 검토
# `ListItemReview`의 input_index · status · output_indices · reason 필드와 검증 계약을 정의한다.
class ListItemReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    input_index: StrictInt
    status: Literal['preserved', 'unsupported', 'removed']
    output_indices: list[StrictInt]
    reason: StrictStr

# 웹/모바일 등 지원 플랫폼의 원문 명시 여부를 평가
# `PlatformAssessment`의 status · platforms · quotes · reason 필드와 검증 계약을 정의한다.
class PlatformAssessment(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: Literal['stated','not_stated','uncertain']
    platforms: list[StrictStr]
    quotes: list[StrictStr]
    reason: StrictStr

# 일반 필드의 판정, 값, 근거 및 목록 원소 검토 포함
# `FieldReview`의 target · status · value · quotes · source_refs 필드와 검증 계약을 정의한다.
class FieldReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target: CoverageTarget
    status: Literal['stated', 'not_stated', 'cleared', 'uncertain']
    value: Value
    quotes: list[StrictStr] = Field(default_factory=list)
    source_refs: list[StrictInt] = Field(default_factory=list)
    reason: StrictStr
    items: list[ListItemReview] = Field(default_factory=list)

# 원문 재검토의 기능/예외/정정/누락·데이터 검토 결과를 모아둠
# `SourceReview`의 feature_changes · exceptions · corrections · issues · semantic_bindings 필드와 검증 계약을 정의한다.
class SourceReview(BaseModel):
    model_config = ConfigDict(extra='forbid')

    feature_changes: list[FeatureReview]
    exceptions: list[ExceptionReview]
    corrections: list[DraftCorrection] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)
    semantic_bindings: list[SemanticBinding] = Field(default_factory=list)
    coverage: list[SourceCoverage] = Field(default_factory=list)
    data_reviews: list[DataItemReview] = Field(default_factory=list)
    field_reviews: list[FieldReview] = Field(default_factory=list)

# 원문 해시/위치/인용 구절 등을 담는 출처 증거
# `Evidence`의 source · digest · start · end · quote 필드와 검증 계약을 정의한다.
class Evidence(BaseModel):
    source: str
    digest: str
    start: int
    end: int
    quote: str

# 변경할 요구사항 필드 경로와 특정 행 ID를 조합한 대상
# `Target`의 path · item 필드와 검증 계약을 정의한다.
class Target(BaseModel, frozen=True):
    path: str
    item: str | None = None

    # 필드의 주소와 행 ID를 합쳐 저장용 고유 키(저장키) 생성
    # 대상의 경로와 행으로 비교용 고유 키를 만든다.
    def key(self) -> str:
        return f'{self.path}@{self.item}' if self.item else self.path

# 하나의 요구사항 값 + 해당 값의 근거 저장
# `Cell`의 value · evidence 필드와 검증 계약을 정의한다.
class Cell(BaseModel):
    value: Value
    evidence: list[Evidence]

# 반복 항목의 내부 행 ID, 종류, 이름 정보 보관
# `Row`의 path · label 필드와 검증 계약을 정의한다.
class Row(BaseModel):
    path: str
    label: str

# 누락/충돌/확인 질문과 대상/선택지/근거 보관
# `Question`의 id · kind · target · answer_hint · text 필드와 검증 계약을 정의한다.
class Question(BaseModel):
    id: str
    kind: Literal['missing', 'conflict', 'clarify']
    target: Target | None = None
    answer_hint: Target | None = None
    text: str | None = None
    options: list[Cell] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)

# 필수 질문에 대한 응답/결정 이력 저장
# `RequiredAnswerRecord`의 question · token · status · raw_answer · reason 필드와 검증 계약을 정의한다.
class RequiredAnswerRecord(BaseModel):
    model_config = ConfigDict(extra='forbid')
    question: Question
    token: str
    status: Literal['answered', 'partial', 'deferred', 'cancelled', 'reopened', 'superseded']
    raw_answer: str = ''
    reason: str | None = None

# `TechnologyDecision`의 area · status · quotes 필드와 검증 계약을 정의한다.
class TechnologyDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    area: StrictStr
    status: Literal['deferred','required']
    quotes: list[StrictStr]

# `TechnologyDecisionRecord`의 area · status · evidence 필드와 검증 계약을 정의한다.
class TechnologyDecisionRecord(BaseModel):
    model_config = ConfigDict(extra='forbid')
    area: StrictStr
    status: Literal['deferred','required']
    evidence: list[Evidence]

# 사용자의 한 턴에 포함된 구조화된 조작
# `TurnOperation`의 action · path · item · value · quotes 필드와 검증 계약을 정의한다.
class TurnOperation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['record', 'extend', 'replace', 'clear', 'remove_item', 'answer']
    path: str
    item: str | None = None
    value: Value
    quotes: list[str]
    reply_to: str | None = None
    previous_text: str | None = None
    evidence_refs: list[str] = Field(default_factory=list)

# 현재 요청의 유형, 처리 방향을 판정한 결과
# `RequestDecision`의 request_id · status · reason 필드와 검증 계약을 정의한다.
class RequestDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_id: str
    status: Literal['resolved', 'withdrawn']
    reason: str

# 질문이 필요한지 및 관련 판단을 기록
# `TurnQuestionDecision`의 question_id · status · target 필드와 검증 계약을 정의한다.
class TurnQuestionDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    question_id: str
    status: Literal['answered', 'partial', 'deferred', 'reopened', 'cancelled']
    target: Target | None = None

# 한 번의 사용자 입력에 대한 변경/질문/판단 계획 묶음
# `TurnPlan`의 intent · technology_decisions · operations · question_decisions · clarification 필드와 검증 계약을 정의한다.
class TurnPlan(BaseModel):
    model_config = ConfigDict(extra='forbid')
    intent: Literal['requirements', 'answer', 'mixed', 'clarify', 'defer', 'proposal_revision', 'information']
    technology_decisions: list[TechnologyDecision] = Field(default_factory=list)
    operations: list[TurnOperation]
    question_decisions: list[TurnQuestionDecision] = Field(default_factory=list)
    clarification: str | None = None
    clarification_target: Target | None = None
    proposal_revision: 'ProposalRevision | None' = None
    request_decisions: list[RequestDecision] = Field(default_factory=list)

# 재검토 과정에서 특정 작업을 교체할 수정안
# `TurnRepairReplacement`의 operation_index · operation 필드와 검증 계약을 정의한다.
class TurnRepairReplacement(BaseModel):
    model_config = ConfigDict(extra='forbid')
    operation_index: int = Field(ge=0, strict=True)
    operation: TurnOperation

# 승인된 전체 계획을 갈아엎지 않고 일부만 교정하는 패치
# `TurnRepair`의 replacements · additions · explanation 필드와 검증 계약을 정의한다.
class TurnRepair(BaseModel):
    model_config = ConfigDict(extra='forbid')
    replacements: list[TurnRepairReplacement] = Field(default_factory=list)
    additions: list[TurnOperation] = Field(default_factory=list)
    explanation: str = ''

# 연관 질문을 종결하는 데 필요한 독립적 검토 정보
# `RelatedQuestionResolution`의 question_id · reason · quote 필드와 검증 계약을 정의한다.
class RelatedQuestionResolution(BaseModel):
    model_config = ConfigDict(extra='forbid')
    question_id: StrictStr
    reason: StrictStr
    quote: StrictStr

# 사용자 입력을 실제로 어떻게 적용할지 검토한 결과
# `TurnReview`의 valid · issues · reviewed_targets · coverage · data_reviews 필드와 검증 계약을 정의한다.
class TurnReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    valid: bool
    issues: list[str]
    reviewed_targets: list[str] = Field(default_factory=list)
    coverage: list[SourceCoverage] = Field(default_factory=list)
    data_reviews: list[DataItemReview] = Field(default_factory=list)
    field_reviews: list[FieldReview] = Field(default_factory=list)
    clarification_decisions: list[StrictStr] = Field(default_factory=list)
    related_question_resolutions: list[RelatedQuestionResolution] = Field(default_factory=list)
    resolved_request_ids: list[StrictStr] = Field(default_factory=list)
    redundant_operation_indices: list[StrictInt] = Field(default_factory=list)
    technology_decision_areas: list[StrictStr] = Field(default_factory=list)

# 변경 이력 한 건의 대상, 이전/새 값, 근거 등의 기록
# `Change`의 target · before · after · evidence 필드와 검증 계약을 정의한다.
class Change(BaseModel):
    target: Target
    before: Value
    after: Value
    evidence: list[Evidence]

# AI가 제안하는 기능별 완료 기준 항목
# `SuggestedCompletion`의 feature_id · criteria 필드와 검증 계약을 정의한다.
class SuggestedCompletion(BaseModel):
    model_config = ConfigDict(extra='forbid')
    feature_id: str
    criteria: list[str]

# 제안 완료 기준과 기존 내용 사이의 충돌 정보
# `CompletionConflict`의 feature_id · criterion_index · reason 필드와 검증 계약을 정의한다.
class CompletionConflict(BaseModel):
    model_config = ConfigDict(extra='forbid')
    feature_id: str
    criterion_index: int = Field(ge=0, strict=True)
    reason: str

# 완료 기준 제안의 검토 결과
# `CompletionReview`의 conflicts · issues · delivery_updates · rejected_delivery_ids · reviewed_patch_ids 필드와 검증 계약을 정의한다.
class CompletionReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    conflicts: list[CompletionConflict]
    issues: list[str] = Field(default_factory=list)
    delivery_updates: list['DeliveryUpdate'] = Field(default_factory=list)
    rejected_delivery_ids: list[str] = Field(default_factory=list)
    reviewed_patch_ids: list[str] = Field(default_factory=list)

# 다른 변경에 영향을 받는 서술형 필드의 변경 후보
# `DependentTextUpdate`의 target · previous_value · value 필드와 검증 계약을 정의한다.
class DependentTextUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target: Target
    previous_value: str
    value: str

# 출시/운영 세부사항에 대한 변경 후보
# `DeliveryUpdate`의 feature_id · value · dependents 필드와 검증 계약을 정의한다.
class DeliveryUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    feature_id: str
    value: str
    dependents: list[DependentTextUpdate] = Field(default_factory=list)

# 기술 영역과 기술 선택, 이유에 대한 AI 제안 항목
# `SuggestedTechnology`의 choice · area · reason 필드와 검증 계약을 정의한다.
class SuggestedTechnology(BaseModel):
    model_config = ConfigDict(extra='forbid')
    choice: str
    area: str | None
    reason: str | None

# 새로 추가하거나 수정할 예외 조건과 대응 방식의 제안
# `SuggestedException`의 condition · system_response · user_guidance · recovery · related_features 필드와 검증 계약을 정의한다.
class SuggestedException(BaseModel):
    model_config = ConfigDict(extra='forbid')
    condition: str
    system_response: str
    user_guidance: str | None
    recovery: str | None
    related_features: list[str]

# 출시/운영 관련 보완 제안
# `SuggestedDeliveryDetail`의 feature_id · choice · reason 필드와 검증 계약을 정의한다.
class SuggestedDeliveryDetail(BaseModel):
    model_config = ConfigDict(extra='forbid')
    feature_id: str
    choice: str
    reason: str

# 예외와 기능 ID의 관련 관계를 제안
# `SuggestedExceptionLink`의 condition · feature_id · reason 필드와 검증 계약을 정의한다.
class SuggestedExceptionLink(BaseModel):
    model_config = ConfigDict(extra='forbid')
    condition: str
    feature_id: str
    reason: str

# 다른 결정에 연동되는 필드값의 변경 후보
# `DependentValueUpdate`의 target · previous_value · value 필드와 검증 계약을 정의한다.
class DependentValueUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target: Target
    previous_value: Value
    value: Value

# 보완 제안의 구체적인 적용 대상과 값 변경
# `SuggestedPatch`의 target · previous_value · value · reason · related_features 필드와 검증 계약을 정의한다.
class SuggestedPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target: Target
    previous_value: Value
    value: Value
    reason: str
    related_features: list[str]
    dependents: list[DependentValueUpdate] = Field(default_factory=list)

# AI 보완 제안에서 공통으로 쓰는 항목들의 기본 모델
# `AdvisoryContent`의 completion · technology · project_type · flow · exceptions 필드와 검증 계약을 정의한다.
class AdvisoryContent(BaseModel):
    model_config = ConfigDict(extra='forbid')
    completion: list[SuggestedCompletion]
    technology: list[SuggestedTechnology]
    project_type: str | None
    flow: str | None
    exceptions: list[SuggestedException]
    exception_links: list[SuggestedExceptionLink] = Field(default_factory=list)
    patches: list[SuggestedPatch] = Field(default_factory=list)

# 확정 전 AI 제안 초안의 자료형
# `AdvisoryDraft`의 delivery_details 필드와 검증 계약을 정의한다.
class AdvisoryDraft(AdvisoryContent):
    delivery_details: list[SuggestedDeliveryDetail] = Field(default_factory=list)

# 제안 재작성/보정 이력을 담는 모델
# `ProposalRevision`의 batch_id · item_ids · draft · reason · quotes 필드와 검증 계약을 정의한다.
class ProposalRevision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    batch_id: str
    item_ids: list[str]
    draft: AdvisoryDraft
    reason: str
    quotes: list[str]

# 날짜/시간처럼 지역화된 운영 시간 정보
# `LocalDeliveryTime`의 hour · minute 필드와 검증 계약을 정의한다.
class LocalDeliveryTime(BaseModel):
    model_config = ConfigDict(extra='forbid')
    hour: int = Field(ge=0, le=23, strict=True)
    minute: int = Field(ge=0, le=59, strict=True)

# 일정/출시 관련 제안
# `DeliverySuggestion`의 feature_id · channel · previous_day_time · reason 필드와 검증 계약을 정의한다.
class DeliverySuggestion(BaseModel):
    model_config = ConfigDict(extra='forbid')
    feature_id: str
    channel: Literal['app_push', 'email', 'sms', 'app_screen', 'web_screen',
                     'kakao', 'messenger', 'slack', 'teams', 'phone'] | None
    previous_day_time: LocalDeliveryTime | None
    reason: str

# LLM이 반환하는 보완 제안 응답의 모델
# `AdvisoryResponse`의 delivery_details 필드와 검증 계약을 정의한다.
class AdvisoryResponse(AdvisoryContent):
    delivery_details: list[DeliverySuggestion]

# `CompletionRepairRecord`의 item_id · before · after · reasons 필드와 검증 계약을 정의한다.
class CompletionRepairRecord(BaseModel):
    model_config = ConfigDict(extra='forbid')
    item_id: str
    before: SuggestedCompletion
    after: SuggestedCompletion
    reasons: list[str]

# P번호가 붙은 AI 제안 묶음과 상태(미확정/승인/거절) 저장
# `AdvisoryBatch`의 id · base_digest · draft · status · selected 필드와 검증 계약을 정의한다.
class AdvisoryBatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str
    base_digest: str
    draft: AdvisoryDraft
    status: Literal['pending', 'approved', 'rejected', 'stale', 'empty', 'superseded'] = 'pending'
    selected: list[str] = Field(default_factory=list)
    decision_text: str | None = None
    rejected_items: list[str] = Field(default_factory=list)
    invalidated_items: list[str] = Field(default_factory=list)
    decision_history: list[str] = Field(default_factory=list)
    active_review_digest: str | None = None
    completion_repairs: list[CompletionRepairRecord] = Field(default_factory=list)
    approval_review_digest: str | None = None
    approval_review: CompletionReview | None = None
    review_digest: str | None = None
    delivery_updates: list[DeliveryUpdate] = Field(default_factory=list)
    reviewed_patch_ids: list[str] = Field(default_factory=list)
    revision_of: str | None = None
    revision_reason: str | None = None
    revision_evidence: list[Evidence] = Field(default_factory=list)
    
    proposal_policy_version: Literal['required-or-requested-v1'] | None = None
    recommendation_request: str | None = None

# 의미 확인에 실패한 사용자 입력과 사유/상태/해결 근거 저장
# `PendingInput`의 id · text · digest · reason · status 필드와 검증 계약을 정의한다.
class PendingInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: str
    text: str
    digest: str
    reason: str
    status: Literal['pending', 'resolved', 'withdrawn'] = 'pending'
    resolved_by: str | None = None

# 요구사항 값, 질문, 원문 이력, 제안, ID 카운터까지 묶어 저장하는 내부 상태 모델
# `ProjectState`의 version · rows · cells · questions · changes 필드와 검증 계약을 정의한다.
class ProjectState(BaseModel):
    model_config = ConfigDict(extra='forbid')

    version: Literal[1] = 1
    # 최초 TXT 접수 상태와 분석 완료는 독립이다. legacy는 기존 프로젝트 호환용이다.
    initial_input_status: Literal['not_received', 'accepted', 'legacy'] = 'not_received'
    initial_document_id: str | None = None
    initial_document_digest: str | None = None
    initial_template_version: str | None = None
    initial_registered_at: str | None = None
    initial_analysis_status: Literal['not_started', 'pending', 'completed', 'failed'] = 'not_started'
    rows: dict[str, Row] = Field(default_factory=dict)
    cells: dict[str, Cell] = Field(default_factory=dict)
    questions: list[Question] = Field(default_factory=list)
    changes: list[Change] = Field(default_factory=list)
    documents: list[str] = Field(default_factory=list)
    pending_declarations: list[str] = Field(default_factory=list)
    focus: Target | None = None
    next_row: int = 1
    next_question: int = 1

    public_ids: dict[str, str] = Field(default_factory=dict)
    next_feature_id: int = 1
    next_screen_id: int = 1
    retired_public_ids: list[str] = Field(default_factory=list)
    deferred_required: list[str] = Field(default_factory=list)
    resolved_required: list[str] = Field(default_factory=list)
    pending_answer_notes: list[dict[str,str]] = Field(default_factory=list)
    technology_decisions: dict[str,TechnologyDecisionRecord] = Field(default_factory=dict)
    required_answer_history: list[RequiredAnswerRecord] = Field(default_factory=list)
    question_priorities: dict[str, int] = Field(default_factory=dict)
    deferred_questions: list[Question] = Field(default_factory=list)
    advisory_batches: list[AdvisoryBatch] = Field(default_factory=list)
    dynamic_question_reasons: dict[str, str] = Field(default_factory=dict)
    assessment_pending: bool = False
    source_review_status: Literal['unreviewed', 'verified', 'failed'] = 'unreviewed'
    source_review_issues: list[str] = Field(default_factory=list)
    proposal_generation_status: Literal['not_requested','pending','empty','failed'] = 'not_requested'
    proposal_generation_digest: str | None = None
    proposal_error_codes: list[str] = Field(default_factory=list)
    source_review_digest: str | None = None
    source_review_version: str | None = None
    retired_optional_questions: list[Question] = Field(default_factory=list)
    input_requests: list[PendingInput] = Field(default_factory=list)

TurnPlan.model_rebuild()

# 각 반복 항목(기능/화면 등)을 어떤 이름 필드로 구별할지 정한 표
IDENTITIES = {
    'goals.metrics': 'name',
    'release_scope.features': 'name',
    'release_scope.tech_stack': 'choice',
    'user_experience.screens': 'screen_or_step',
    'policies.exceptions': 'condition',
    'data_rules.fields': 'name',
    'release_plan.milestones': 'stage',
    'release_plan.glossary_and_references': 'name',
}
# 참/거짓만 들어가야 하는 필드
BOOL_FIELDS = {'release_scope.features.included_in_release', 'data_rules.fields.required'}
# JSON의 영문 필드 주소를 사람이 읽기 쉬운 한국어 이름으로 바꿀 표
LABELS = {
    'overview.project_name': '프로젝트명',
    'overview.team_name': '팀명',
    'overview.team_members': '팀원',
    'overview.written_on': '작성일',
    'overview.summary': '개요',
    'user_problem.target_users': '대상 사용자',
    'user_problem.usage_context': '사용 상황',
    'user_problem.current_method': '현재 방식',
    'user_problem.pain_points': '문제점',
    'user_problem.evidence': '문제 근거',
    'goals.expected_change': '기대 변화',
    'goals.metrics.name': '지표 이름',
    'goals.metrics.current_value': '현재값',
    'goals.metrics.target_value': '목표값',
    'goals.metrics.measurement_method': '측정 방법',
    'goals.metrics.measurement_timing': '확인 시점',
    'release_scope.features.id': '기능 ID',
    'release_scope.features.name': '기능 이름',
    'release_scope.features.done_criteria': '사용자 완료 기준',
    'release_scope.project_type': '프로젝트 유형',
    'release_scope.tech_stack.area': '기술 영역',
    'release_scope.tech_stack.choice': '기술 선택',
    'release_scope.tech_stack.reason': '기술 선택 이유',
    'release_scope.tech_stack.origin': '기술 출처',
    'release_scope.features.behavior_and_value': '기능 동작',
    'release_scope.features.priority': '우선순위',
    'release_scope.features.included_in_release': '출시 포함 여부',
    'release_scope.out_of_scope': '출시 제외 범위',
    'release_scope.supported_platforms': '지원 플랫폼',
    'release_scope.service_components_and_integrations': '시스템 구성과 연동',
    'release_scope.access_install_and_run': '접근과 실행 방법',
    'user_experience.flow': '사용 흐름',
    'user_experience.screens.id': '화면 ID',
    'user_experience.screens.related_features': '화면 관련 기능',
    'user_experience.screens.screen_or_step': '화면 이름',
    'user_experience.screens.displayed_information': '표시 정보',
    'user_experience.screens.input_fields': '입력 항목',
    'user_experience.screens.user_action': '사용자 동작',
    'user_experience.screens.next_screen': '다음 화면',
    'user_experience.design_links': '디자인 링크',
    'policies.eligibility_and_permissions': '이용 자격과 권한',
    'policies.behavior_and_state_changes': '동작과 상태 변경',
    'policies.exceptions.condition': '예외 조건',
    'policies.exceptions.related_features': '예외 관련 기능',
    'policies.exceptions.system_response': '시스템 처리',
    'policies.exceptions.user_guidance': '사용자 안내',
    'policies.exceptions.recovery': '복구 방법',
    'policies.open_considerations': '추가 고려 사항',
    'data_rules.fields.name': '데이터 이름',
    'data_rules.fields.related_features': '데이터 관련 기능',
    'data_rules.fields.purpose': '데이터 목적',
    'data_rules.fields.source': '데이터 출처',
    'data_rules.fields.format_and_structure': '데이터 형식',
    'data_rules.fields.required': '필수 여부',
    'data_rules.storage_and_management': '저장과 관리',
    'data_rules.input_validation': '입력 검증',
    'data_rules.error_and_integrity_handling': '오류와 무결성 처리',
    'release_plan.milestones.stage': '작업 단계',
    'release_plan.milestones.schedule': '일정',
    'release_plan.milestones.owner': '담당자',
    'release_plan.milestones.deliverable': '산출물',
    'release_plan.milestones.completion_criteria': '완료 기준',
    'release_plan.pre_launch_checks': '출시 전 점검',
    'release_plan.post_launch_checks': '출시 후 점검',
    'release_plan.glossary_and_references.name': '용어 이름',
    'release_plan.glossary_and_references.definition': '용어 정의',
    'release_plan.glossary_and_references.url': '참고 링크',
}

# 입력한 글의 공백 정리
# 구조화 값을 비교·해시 계산에 사용할 일관된 문자열로 직렬화한다.
def compact(text: str) -> str:
    return ' '.join(unicodedata.normalize('NFC', text).split())

# 공백이 제거된 이름들을 비교해 같은 항목인지 확인(정규화)
# 행의 식별 필드에서 기존 항목과 비교할 키를 만든다.
def identity(text: str) -> str:
    return re.sub(r'\s+', '', compact(text))

# 내부 State를 최종 8영역 요구사항 JSON으로 내보내는데 사용
# 요구사항 양식의 필드·자료형을 읽고 상태를 호환 JSON으로 내보낸다.
class Template:
    # 이 처리 단계에서 사용하는 모델·대상·원문·검토 문맥을 초기화한다.
    def __init__(self, path: Path):
        self.data = json.loads(path.read_text(encoding='utf-8-sig'))
        self.fields: dict[str, str] = {}
        self.rows: dict[str, dict] = {}
        for section, fields in self.data.items():
            for name, default in fields.items():
                path = f'{section}.{name}'
                if isinstance(default, list) and default and isinstance(default[0], dict):
                    self.rows[path] = default[0]
                    for field, value in default[0].items():
                        self.add_field(f'{path}.{field}', value)
                else:
                    self.add_field(path, default)

        old_rows = set(IDENTITIES) - {'release_scope.tech_stack'}
        new_fields = {
            'release_scope.features.id', 'release_scope.features.done_criteria',
            'release_scope.project_type', *(f'release_scope.tech_stack.{f}' for f in ('area','choice','reason','origin')),
            'user_experience.screens.id', 'user_experience.screens.related_features',
            'policies.exceptions.related_features', 'data_rules.fields.related_features',
        }
        new_schema = set(self.rows) == set(IDENTITIES) and set(self.fields) == set(LABELS)
        legacy_schema = set(self.rows) == old_rows and set(self.fields) == set(LABELS) - new_fields
        if not (new_schema or legacy_schema):
            raise ValueError('planning-template.json의 필드 구성이 올바르지 않아.')

    # 템플릿의 각 필드이 글/목록/불리언 중 무엇인지
    # 템플릿의 필드 경로·자료형·표시 정보를 등록한다.
    def add_field(self, path: str, default):
        self.fields[path] = (
            'bool' if path in BOOL_FIELDS else 'list' if isinstance(default, list) else 'text'
        )

    # State 값 > 사람이 읽는 요구사항 JSON 형태로 변환
    # 현재 상태의 셀과 행을 기존 요구사항 JSON 스키마로 내보낸다.
    def export(self, state: ProjectState) -> dict:
        if 'release_scope.features.id' in self.fields:
            validate_public_ids(state)
        result = deepcopy(self.data)
        disputed = {
            q.target.key() for q in state.questions if q.kind == 'conflict' and q.target
        }
        for path in self.rows:
            section, field = path.split('.')
            result[section][field] = []
        for path in self.fields:
            parts = path.split('.')
            if len(parts) == 2 and path in state.cells and path not in disputed:
                result[parts[0]][parts[1]] = state.cells[path].value
        uncertain_exclusions = {
            identity(row.label) for item, row in state.rows.items()
            if row.path == 'release_scope.features'
            and f'release_scope.features.included_in_release@{item}' in disputed
        }
        result['release_scope']['out_of_scope'] = [
            name for name in result['release_scope']['out_of_scope']
            if identity(name) not in uncertain_exclusions
        ]
        for item, row in state.rows.items():
            section, array = row.path.split('.')
            output = deepcopy(self.rows[row.path])
            for field in output:
                target = Target(path=f'{row.path}.{field}', item=item)
                cell = state.cells.get(target.key())
                if cell and target.key() not in disputed:
                    output[field] = cell.value
            if row.path == 'release_scope.features' and 'id' in output:
                output['id'] = state.public_ids.get(item)
            elif row.path == 'user_experience.screens' and 'id' in output:

                output['id'] = None
            if row.path == 'release_scope.tech_stack' and 'origin' in output:
                choice = state.cells.get(f'{row.path}.choice@{item}')
                output['origin'] = ('approved_proposal' if choice and any(
                    ref.source == '사용자 제안 승인' and any((b.decision_text == ref.quote or ref.quote in b.decision_history) and bool(b.selected) for b in state.advisory_batches)
                    for ref in choice.evidence) else 'explicit' if choice else None)
            if any(value is not None and value != [] for value in output.values()):
                result[section][array].append(output)
        return result

# 어느 종류의 행에 FEAT·SCR 공개 번호를 붙일지
PUBLIC_ID_ROWS = {'release_scope.features': ('FEAT', 'next_feature_id'),
                  'user_experience.screens': ('SCR', 'next_screen_id')}
# 프로그램이 직접 만들어야 하는 공개 ID 필드들의 주소
PUBLIC_ID_PATHS = {f'{path}.id' for path in PUBLIC_ID_ROWS}

# 기능 ID들을 연결하는 필드들의 주소
FEATURE_LINK_PATHS = {
    'user_experience.screens.related_features',
    'policies.exceptions.related_features',
    'data_rules.fields.related_features',
}

# 자동 발급 ID 등 프로그램 전용 필드
SYSTEM_OWNED_PATHS = PUBLIC_ID_PATHS | {'release_scope.tech_stack.origin'}

def evidence_backed_empty_list(path, cell):
    """명시적 부재를 저장한 목록 셀만 인정한다. 자동값/관계 삭제와는 다르다."""
    return (path not in FEATURE_LINK_PATHS and path not in SYSTEM_OWNED_PATHS
            and cell is not None and cell.value == []
            and bool(cell.evidence) and any(e.quote.strip() for e in cell.evidence))


# 공개 ID가 없는 기능/화면 행에 고유한 FEAT/SCR 번호 발급(기존 ID를 유지하며 필요한 공개 ID만 발급)
# 기존 ID를 유지하고 아직 없는 기능·행에만 중복 없는 공개 ID를 부여한다.
def ensure_public_ids(state: ProjectState) -> None:
    for row_id, row in state.rows.items():
        if row.path not in PUBLIC_ID_ROWS or row_id in state.public_ids:
            continue
        prefix, counter = PUBLIC_ID_ROWS[row.path]
        number = max(1, getattr(state, counter))
        used = set(state.public_ids.values()) | set(state.retired_public_ids)
        while f'{prefix}-{number:03d}' in used:
            number += 1
        state.public_ids[row_id] = f'{prefix}-{number:03d}'
        setattr(state, counter, number + 1)

    for prefix, counter in PUBLIC_ID_ROWS.values():
        numbers = [int(value.split('-', 1)[1]) for value in
                   [*state.public_ids.values(), *state.retired_public_ids]
                   if re.fullmatch(rf'{prefix}-\d+', value)]
        if numbers:
            setattr(state, counter, max(getattr(state, counter), max(numbers) + 1))

# 공개 ID의 중복/폐기 ID 재사용/잘못된 행 연결 검사(공개 ID의 유일성, 참조 무결성 검증)
# 기능과 행의 공개 ID가 중복되지 않고 참조 가능한지 검사한다.
def validate_public_ids(state: ProjectState) -> None:
    ensure_public_ids(state)
    known = list(state.public_ids.values())
    if set(known) & set(state.retired_public_ids):
        raise ValueError('삭제된 ID를 다시 사용했어.')
    if len(set(known)) != len(known):
        raise ValueError('중복된 기능 또는 화면 ID가 있어.')
    for row_id, public_id in state.public_ids.items():
        row = state.rows.get(row_id)
        if row is None or row.path not in PUBLIC_ID_ROWS:
            raise ValueError('사용하지 않는 기능 또는 화면 ID가 연결돼 있어.')
        prefix, _ = PUBLIC_ID_ROWS[row.path]
        if re.fullmatch(rf'{prefix}-\d{{3,}}', public_id) is None:
            raise ValueError('기능 또는 화면 ID 형식이 잘못됐어.')
    known_features = {value for row_id, value in state.public_ids.items()
                      if state.rows[row_id].path == 'release_scope.features'}
    for key, cell in state.cells.items():
        if key.partition('@')[0] in FEATURE_LINK_PATHS and (
            not isinstance(cell.value, list) or any(value not in known_features for value in cell.value)
        ):
            raise ValueError(f'존재하지 않는 관련 기능 ID가 있어: {key}')

# 사용자가 말한 이름이나 ID가 어느 행인지 찾기 > 입력된 행 이름/내부 ID/공개 ID/별칭을 같은 그룹의 실제 행 ID에 연결
# 행의 식별값과 이름이 지정한 대상에 대응하는지 비교한다.
def row_matches(state: ProjectState, row_path: str, reference: str, aliases=None) -> set[str]:
    raw = compact(reference)
    if not raw:
        return set()
    alias = (aliases or {}).get((row_path, raw))
    if re.fullmatch(r'(?:FEAT|SCR)-[0-9]+|R[0-9]+', raw, re.I):
        exact = {rid for rid, row in state.rows.items() if row.path == row_path
                 and raw.casefold() in (rid.casefold(), state.public_ids.get(rid, '').casefold())}
        if not exact:
            return set()
        return exact
    matches = {rid for rid, row in state.rows.items() if row.path == row_path
               and (identity(row.label) == identity(raw) or identity(rid) == identity(raw)
                    or identity(state.public_ids.get(rid, '')) == identity(raw))}
    if alias in state.rows and state.rows[alias].path == row_path:
        matches.add(alias)
    return matches

# 저장 직전의 전체 상태 검사. 필드 자료형/행 참조/질문/공개 ID/근거 이력을 순서대로 검증
# 템플릿 자료형·행 ID·기능 참조·근거·질문·제안 상태의 전체 유효성을 검사한다.
def validate_state(template: Template, state: ProjectState) -> None:
    registration = (state.initial_document_id, state.initial_document_digest,
                    state.initial_template_version, state.initial_registered_at)
    if state.initial_input_status == 'accepted':
        if (not all(isinstance(v, str) and v.strip() for v in registration)
                or not re.fullmatch(r'DOC-[0-9]{6,}', state.initial_document_id or '')
                or not re.fullmatch(r'[0-9a-f]{64}', state.initial_document_digest or '')
                or state.initial_analysis_status == 'not_started'):
            raise ValueError('최초 TXT 등록 상태와 원문 정보가 일치하지 않아.')
    elif any(v is not None for v in registration) or state.initial_analysis_status != (
            'completed' if state.initial_input_status == 'legacy' else 'not_started'):
        raise ValueError('최초 TXT 미등록 또는 기존 프로젝트 상태가 올바르지 않아.')
    from core.technology_policy import ROLE_LABELS
    for area,decision in state.technology_decisions.items():
        if area not in ROLE_LABELS or decision.area!=area or not decision.evidence:
            raise ValueError('기술 결정의 영역 또는 원문 근거가 올바르지 않아.')
    if (state.proposal_generation_status!='not_requested' and not state.proposal_generation_digest
            or state.proposal_generation_digest is not None and not re.fullmatch(r'[0-9a-f]{64}',state.proposal_generation_digest)
            or (state.proposal_generation_status=='failed') != bool(state.proposal_error_codes)
            or any(not code.strip() for code in state.proposal_error_codes)):
        raise ValueError('제안 생성 상태와 근거 해시·오류 기록이 일치하지 않아.')
    for i,request in enumerate(state.input_requests,1):
        if (request.id != f'I{i:04d}' or not request.text.strip() or not request.reason.strip()
                or request.digest != sha256(request.text.encode('utf-8')).hexdigest()
                or bool(request.resolved_by) != (request.status != 'pending')):
            raise ValueError('미반영 요청의 식별자·상태·원문이 올바르지 않아.')
    names = set()
    for rid, row in state.rows.items():
        if row.path not in template.rows or not rid or '@' in rid or not compact(row.label):
            raise ValueError(f'잘못된 항목 구조: {rid}')
        name = (row.path, identity(row.label))
        if name in names:
            raise ValueError(f'중복된 항목 이름: {row.label}')
        names.add(name)
    for key, cell in state.cells.items():
        path, separator, rid = key.partition('@')
        if path not in template.fields or path in SYSTEM_OWNED_PATHS:
            raise ValueError(f'저장할 수 없는 필드: {path}')
        row_path = path.rpartition('.')[0]
        if row_path in template.rows:
            if not separator or rid not in state.rows or state.rows[rid].path != row_path:
                raise ValueError(f'잘못된 항목 참조: {key}')
        elif separator:
            raise ValueError(f'단일 필드에 항목 참조가 있어: {key}')
        kind = template.fields[path]
        value = cell.value
        if not (value is None or (kind == 'text' and isinstance(value, str))
                or (kind == 'bool' and type(value) is bool)
                or (kind == 'list' and isinstance(value, list) and all(isinstance(v, str) for v in value))):
            raise ValueError(f'필드 자료형이 맞지 않아: {key}')
        if separator and path == f'{row_path}.{IDENTITIES[row_path]}' and value is not None:
            if not isinstance(value, str) or identity(value) != identity(state.rows[rid].label):
                raise ValueError(f'항목 이름과 값이 일치하지 않아: {key}')
    if len({q.id for q in state.questions}) != len(state.questions):
        raise ValueError('중복된 질문 ID가 있어.')
    for q in state.questions:
        if q.target is not None:
            target = q.target
            row_path = target.path.rpartition('.')[0]
            if target.path not in template.fields or target.path in SYSTEM_OWNED_PATHS:
                raise ValueError('질문의 저장 대상이 올바르지 않아.')
            if row_path in template.rows and (not target.item or target.item not in state.rows
                                             or state.rows[target.item].path != row_path):
                raise ValueError('질문이 존재하지 않는 항목을 참조해.')
            if row_path not in template.rows and target.item is not None:
                raise ValueError('단일 필드의 질문 대상이 올바르지 않아.')
    if len({q.id for q in [*state.questions, *state.deferred_questions]}) != len(state.questions) + len(state.deferred_questions):
        raise ValueError('대기/보류 질문 ID가 중복돼.')
    if len({q.id for q in state.retired_optional_questions}) != len(state.retired_optional_questions) or {q.id for q in state.retired_optional_questions} & {q.id for q in [*state.questions,*state.deferred_questions]}:
        raise ValueError('종료한 선택 질문 ID를 재사용할 수 없어.')
    if any(not reason.strip() or len(reason)>1200 for reason in state.dynamic_question_reasons.values()):
        raise ValueError('동적 질문 이유가 올바르지 않아.')
    if any(type(n) is not int or not 0 <= n <= 100 for n in state.question_priorities.values()):
        raise ValueError('질문 중요도 범위가 올바르지 않아.')
    if len({b.id for b in state.advisory_batches}) != len(state.advisory_batches):
        raise ValueError('제안 ID가 중복돼.')
    if sum(b.status == 'pending' for b in state.advisory_batches) > 1:
        raise ValueError('검토 대기 제안이 중복돼.')
    for i,batch in enumerate(state.advisory_batches,1):
        if batch.revision_of is not None:
            prior = next((b for b in state.advisory_batches[:i-1] if b.id == batch.revision_of), None)
            if prior is None or prior.status != 'superseded' or not batch.revision_evidence or not batch.revision_reason:
                raise ValueError('제안 개정 이력이 올바르지 않아.')
        if batch.id != f'P{i:04d}' or not re.fullmatch(r'[0-9a-f]{64}',batch.base_digest):
            raise ValueError('제안 식별자 또는 기준 해시가 올바르지 않아.')
        from proposals.proposal_flow import suggestion_items
        ids={i for i,_,_ in suggestion_items(batch.draft)}
        versions = {i: v for i,k,v in suggestion_items(batch.draft) if k == 'C'}
        for repair in batch.completion_repairs:
            if (repair.item_id not in versions or versions[repair.item_id] != repair.before
                    or repair.before.feature_id != repair.after.feature_id
                    or repair.before == repair.after or not repair.reasons
                    or not all(reason.strip() for reason in repair.reasons)
                    or len(repair.before.criteria) != len(repair.after.criteria)):
                raise ValueError('제안 교정 이력이 올바르지 않아.')
            versions[repair.item_id] = repair.after
        if (batch.approval_review is None) != (batch.approval_review_digest is None):
            raise ValueError('제안 검토 기록이 불완전해.')
        if batch.approval_review_digest is not None and (not re.fullmatch(r'[0-9a-f]{64}',batch.approval_review_digest)
                or batch.approval_review.conflicts or batch.approval_review.issues or batch.approval_review.rejected_delivery_ids):
            raise ValueError('제안 검토 기록이 올바르지 않아.')
        if len(batch.selected)!=len(set(batch.selected)) or not set(batch.selected)<=ids:
            raise ValueError('제안 승인 선택 항목이 올바르지 않아.')
        decided = batch.selected + batch.rejected_items + batch.invalidated_items
        if len(decided) != len(set(decided)) or not set(decided) <= ids:
            raise ValueError('제안 개별 상태가 올바르지 않아.')
        if batch.selected and not batch.decision_text:
            raise ValueError('제안 승인 기록이 없어.')
        if batch.status in ('approved','rejected') and not batch.decision_text:
            raise ValueError('제안 결정 기록이 없어.')
        if batch.status == 'pending' and ids <= set(decided):
            raise ValueError('대기 항목이 없어.')
        if batch.status=='empty' and ids or batch.status!='empty' and not ids:
            raise ValueError('제안 상태와 항목이 일치하지 않아.')
    history_ids = {}
    for record in state.required_answer_history:
        qid = record.question.id
        dynamic = record.token == f'decision:{qid}'
        if not re.fullmatch(r'Q[0-9]{4,}', qid) or (
            not dynamic and (not record.question.text or not record.question.text.startswith(f'[필수확인:{record.token}]'))
        ):
            raise ValueError('질문 이력의 ID 또는 확인 대상이 올바르지 않아.')
        address=(record.token, record.question.target or record.question.answer_hint)
        if qid in history_ids and history_ids[qid] != address and not (
                history_ids[qid][0] == address[0] and history_ids[qid][1] is None and address[1] is not None):
            raise ValueError('질문 이력의 ID를 다른 대상에 재사용할 수 없어.')
        history_ids[qid] = address
    for q in state.questions:
        prior = history_ids.get(q.id)
        if prior and ((q.target or q.answer_hint) != prior[1] or
                      prior[0] != f'decision:{q.id}' and (not q.text or not q.text.startswith(f'[필수확인:{prior[0]}]'))):
            raise ValueError('질문 ID가 다른 확인 대상에 재사용됐어.')
    used_rows = set(state.rows) | {c.target.item for c in state.changes if c.target.item}
    for current, attr in ((used_rows, 'next_row'), ({q.id for q in [*state.questions, *state.deferred_questions,*state.retired_optional_questions]} | set(history_ids), 'next_question')):
        prefix = 'R' if attr == 'next_row' else 'Q'
        numbers = [int(v[1:]) for v in current if re.fullmatch(prefix + r'[0-9]+', v)]
        setattr(state, attr, max(1, getattr(state, attr), max(numbers, default=0) + 1))
    if state.focus is not None:
        focus = state.focus
        row_path = focus.path.rpartition('.')[0]
        if focus.path not in template.fields or focus.path in SYSTEM_OWNED_PATHS:
            raise ValueError('직전 수정 대상이 올바르지 않아.')
        if row_path in template.rows and (focus.item not in state.rows or state.rows[focus.item].path != row_path):
            raise ValueError('직전 수정 대상 행이 존재하지 않아.')
        if row_path not in template.rows and focus.item is not None:
            raise ValueError('직전 수정 대상이 단일 필드와 맞지 않아.')
    if 'release_scope.features.id' in template.fields:
        validate_public_ids(state)

# State 여러 곳에 있는 원문 근거를 하나로 모음
# 프로젝트 상태에 저장된 원문 근거를 수집한다.
def state_evidence(state: ProjectState):
    for decision in state.technology_decisions.values():
        yield from decision.evidence
    for batch in state.advisory_batches:
        yield from batch.revision_evidence
    for cell in state.cells.values():
        yield from cell.evidence
    for question in [*state.questions, *state.deferred_questions, *state.retired_optional_questions]:
        yield from question.evidence
        for option in question.options:
            yield from option.evidence
    for event in state.required_answer_history:
        yield from event.question.evidence
    for change in state.changes:
        yield from change.evidence

# State 변경 전/후를 비교해 기존 ID/이력/근거의 훼손 여부 검사
# 기존 상태와 새 상태를 비교해 근거·승인·이력이 부당하게 변경되지 않았는지 검사한다.
def validate_transition(template: Template, before: ProjectState, after: ProjectState, text: str):
    validate_state(template, after)
    # 등록 메타데이터는 모델 작업이 수정할 수 없다. 등록/분석 서비스만 별도 저장한다.
    for key in ('initial_input_status','initial_document_id','initial_document_digest',
                'initial_template_version','initial_registered_at','initial_analysis_status'):
        if getattr(before,key) != getattr(after,key):
            raise ValueError('요구사항 변경 중 최초 등록 상태를 변경할 수 없어.')
    if set(before.technology_decisions)-set(after.technology_decisions):
        raise ValueError('기술 결정은 삭제하지 말고 새 결정으로 변경해야 해.')
    for area,decision in after.technology_decisions.items():
        if before.technology_decisions.get(area)!=decision and not any(ref.quote and ref.quote in text and ref.digest==sha256(text.strip().encode()).hexdigest() for ref in decision.evidence):
            raise ValueError('기술 결정 변경의 현재 원문 근거가 없어.')
    if len(after.input_requests) < len(before.input_requests):
        raise ValueError('입력 요청 이력을 삭제할 수 없어.')
    for old,new in zip(before.input_requests,after.input_requests):
        if ((old.id,old.text,old.digest,old.reason) != (new.id,new.text,new.digest,new.reason)
                or (old.status != 'pending' and old != new)
                or (new != old and (not new.resolved_by or new.resolved_by not in text))):
            raise ValueError('입력 요청 이력 또는 해결 근거가 올바르지 않아.')
    for rid, public in before.public_ids.items():
        if rid in after.rows and after.public_ids.get(rid) != public:
            raise ValueError('기존 공개 ID를 변경할 수 없어.')
        if rid not in after.rows and public not in after.retired_public_ids:
            raise ValueError('삭제한 공개 ID의 재사용을 방지해야 해.')
    if not set(before.retired_public_ids).issubset(after.retired_public_ids):
        raise ValueError('삭제된 ID 기록을 변경할 수 없어.')
    if after.required_answer_history[:len(before.required_answer_history)] != before.required_answer_history:
        raise ValueError('기존 질문 답변 이력을 변경할 수 없어.')
    for event in after.required_answer_history[len(before.required_answer_history):]:
        if event.raw_answer and event.raw_answer not in text:
            raise ValueError('질문 답변 이력의 원문을 확인할 수 없어.')
    if after.retired_optional_questions[:len(before.retired_optional_questions)] != before.retired_optional_questions:
        raise ValueError('종료한 선택 질문 이력을 변경할 수 없어.')
    if len(after.advisory_batches) < len(before.advisory_batches):
        raise ValueError('기존 제안 이력을 삭제할 수 없어.')
    if any(b.status not in ('pending','empty') for b in after.advisory_batches[len(before.advisory_batches):]):
        raise ValueError('신규 제안이 승인 없이 확정됐어.')
    for old, new in zip(before.advisory_batches, after.advisory_batches):
        if ((old.id, old.base_digest, old.draft,old.proposal_policy_version,old.recommendation_request) !=
                (new.id, new.base_digest, new.draft,new.proposal_policy_version,new.recommendation_request)
                or (old.status != 'pending' and old != new)):
            raise ValueError('기존 제안 원본 또는 확정 이력을 변경할 수 없어.')
        if (not set(old.selected) <= set(new.selected) or not set(old.rejected_items) <= set(new.rejected_items) or not set(old.invalidated_items) <= set(new.invalidated_items) or new.decision_history[:len(old.decision_history)] != old.decision_history):
            raise ValueError('제안 결정 이력을 변경할 수 없어.')
        if new.completion_repairs[:len(old.completion_repairs)] != old.completion_repairs:
            raise ValueError('기존 제안 교정 이력을 변경할 수 없어.')
        from proposals.proposal_flow import suggestion_items
        added_repairs = new.completion_repairs[len(old.completion_repairs):]
        if added_repairs:
            command = re.fullmatch(r'\s*/approve\s+(P\d{4,})(?:\s+([A-Z]\d+(?:,[A-Z]\d+)*))?\s*',text,re.I)
            allowed = set(command.group(2).upper().split(',')) if command and command.group(2) else {i for i,_,_ in suggestion_items(old.draft)}
            if (not command or command.group(1).upper() != old.id or old.status != 'pending'
                    or any(r.item_id not in allowed or r.item_id in old.selected+old.rejected_items+old.invalidated_items for r in added_repairs)
                    or new.selected != old.selected or new.rejected_items != old.rejected_items
                    or before.cells != after.cells):
                raise ValueError('승인 대기 교정 범위 또는 확정 데이터 보호 위반')
        if any(entry not in text for entry in new.decision_history[len(old.decision_history):]):
            raise ValueError('제안 결정 근거가 없어.')
        if new.selected != old.selected and (not new.decision_text or new.decision_text not in text):
            raise ValueError('제안 결정에 사용자 승인/반려 근거가 없어.')
    if after.changes[:len(before.changes)] != before.changes:
        raise ValueError('기존 변경 이력을 수정할 수 없어.')
    prior = {}
    for ref in state_evidence(before):
        prior.setdefault(ref.digest, []).append(ref)
    source_texts = {sha256(t.encode('utf-8')).hexdigest(): t for t in (text, text.strip())}
    verified = set()
    for ref in state_evidence(after):
        signature = (ref.source, ref.digest, ref.start, ref.end, ref.quote)
        if signature in verified:
            continue
        verified.add(signature)
        if ref.end <= ref.start or ref.start < 0 or not ref.quote or ref.end-ref.start != len(ref.quote):
            raise ValueError('원문 근거의 위치가 올바르지 않아.')
        current = source_texts.get(ref.digest)
        if current is not None and ref.end <= len(current) and current[ref.start:ref.end] == ref.quote:
            continue
        if any(old.source == ref.source and old.start <= ref.start and ref.end <= old.end
               and old.quote[ref.start-old.start:ref.end-old.start] == ref.quote
               for old in prior.get(ref.digest, [])):
            continue
        raise ValueError('현재 원문 또는 기존 기록에서 확인할 수 없는 근거가 있어.')
    for key, cell in after.cells.items():
        if cell.value not in (None, [], '') and before.cells.get(key) != cell and not cell.evidence:
            raise ValueError(f'새로운 값에 원문 근거가 없어: {key}')
