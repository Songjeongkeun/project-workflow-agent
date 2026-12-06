"""
QA 검사항목 및 검사 결과 스키마
"""
from enum import Enum
from pydantic import BaseModel, ConfigDict, Field


class TestStatus(str, Enum):
    """
    테스트 판정 기준
    """
    PASS = "PASS" 
    FAIL = "FAIL"
    NOT_APPLICABLE = "NOT_APPLICABLE" # 해당 없는 경우
    NOT_TESTED = "NOT_TESTED" # 기능 존재 여부 확정 불가 (1차 테스트)


class EvidenceType(str, Enum):
    """검사 근거의 종류"""
    BROWSER = "BROWSER"  # 실제 브라우저 실행
    STATIC = "STATIC"  # 문서 또는 소스 코드 분석
    MIXED = "MIXED"  # 브라우저 실행 및 정적 분석
    NONE = "NONE"  # 근거 없음 또는 미확인


class TestEvidence(BaseModel):
    """모델이 보고하는 검사 근거 (검증된 호출 기록 자체는 아님)"""
    model_config = ConfigDict(extra="forbid")

    evidence_type: EvidenceType
    tool: str = Field(description="실제 사용한 도구명, 정적 분석이면 '-' 가능")
    source: str = Field(description="화면 URL, 화면 위치 또는 실제 파일 및 코드 위치")
    observation: str = Field(description="직접 확인한 화면 반응 또는 코드 및 문서 근거")


class TestItem(BaseModel):
    """
    공통 체크리스트 검사항목
    """
    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="검사항목 ID")
    test_name: str = Field(description="검사 항목 및 목표")
    description: str = Field(description="검사 내용")


class TestChecklist(BaseModel):
    """
    전체 테스트 체크리스트 관리
    """
    model_config = ConfigDict(extra="forbid")
    
    items: list[TestItem]


class TestResult(BaseModel):
    """
    개별 테스트 결과
    """
    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="검사항목 ID")
    test_name: str = Field(description="검사 항목 및 목표")
    input_action: str = Field(description="실제 입력값 및 수행 행동")
    expected_result: str = Field(description="기대 결과")
    actual_result: str = Field(description="실제 관찰 결과")
    status: TestStatus
    note: str = Field(description="오류 원인, 미검사 사유 및 비고")
    evidence: list[TestEvidence] = Field(
        default_factory=list,
        description="실제 검사에서 확인한 근거 목록. 근거가 없으면 빈 배열"
    )


class TestResults(BaseModel):
    """
    1차 또는 2차 테스트 전체 결과 관리
    """
    model_config = ConfigDict(extra="forbid")
    results: list[TestResult]

    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        """Codex strict schema; local model defaults remain unchanged."""
        schema = super().model_json_schema(*args, **kwargs)

        def make_strict(node):
            if not isinstance(node, dict):
                return
            if "$ref" in node:
                for key in ("description", "title", "default"):
                    node.pop(key, None)
            node.pop("default", None)
            if node.get("type") == "object" and "properties" in node:
                node["additionalProperties"] = False
                node["required"] = list(node["properties"])
            for key in ("properties", "$defs", "definitions"):
                for child in node.get(key, {}).values():
                    make_strict(child)
            for key in ("items", "additionalProperties", "not"):
                make_strict(node.get(key))
            for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
                for child in node.get(key, []):
                    make_strict(child)

        make_strict(schema)
        return schema


class VerifiedTestResult(TestResult):
    """Python 검증 이후 저장하는 개별 결과 (Codex 출력 스키마와 분리)"""
    evidence_ids: list[str] = Field(
        default_factory=list,
        description="Python이 현재 실행 로그에서 확인한 Playwright 호출 ID 목록"
    )


class VerifiedTestResults(TestResults):
    """검증 이후 저장하는 전체 결과"""
    results: list[VerifiedTestResult]
    evidence_log: str | None = Field(
        default=None,
        description="현재 실행의 Playwright JSONL 기록 경로"
    )
