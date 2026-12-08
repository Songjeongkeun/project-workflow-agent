"""
보안 테스트 검사항목 및 결과 스키마
"""

from enum import Enum
from pathlib import Path
from pydantic import BaseModel, ConfigDict, Field


class TestStatus(str, Enum):
    """보안 테스트 판정 기준"""
    PASS = "PASS"
    FAIL = "FAIL"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    NOT_TESTED = "NOT_TESTED"


class SecurityTestType(str, Enum):
    """보안 검사 유형"""
    SCA = "SCA"
    SAST = "SAST"
    DYNAMIC = "DYNAMIC"


class TestItem(BaseModel):
    """개별 보안 검사항목"""
    model_config = ConfigDict(extra="forbid")
    id: str = Field(description="검사항목 ID")
    test_name: str = Field(description="검사 항목 및 목표")
    description: str = Field(description="검사 내용")


class TestChecklist(BaseModel):
    """전체 보안 체크리스트"""
    model_config = ConfigDict(extra="forbid")
    items: list[TestItem]


class EvidenceType(str, Enum):
    """검사 근거 유형"""
    SCANNER = "SCANNER"
    STATIC = "STATIC"
    BROWSER = "BROWSER"
    MIXED = "MIXED"
    NONE = "NONE"


class TestEvidence(BaseModel):
    """보안 검사 근거"""
    model_config = ConfigDict(extra="forbid")
    evidence_type: EvidenceType

    tool: str = Field(description="실제 사용한 검사 도구")
    source: str = Field(description="파일 경로, 코드 위치 또는 실행 URL")
    observation: str = Field(description="실제 검사에서 확인된 근거")


class TestResult(BaseModel):
    """단계별 보안 테스트 결과"""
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
        description="실제 검사 근거 목록"
    )


class TestResults(BaseModel):
    """단계별 보안 테스트 결과"""
    model_config = ConfigDict(extra="forbid")
    results: list[TestResult]

    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        """Codex strict JSON Schema 변환"""
        schema = super().model_json_schema(*args, **kwargs)

        def make_strict(node):
            if not isinstance(node, dict):
                return
            if "$ref" in node:
                for key in (
                    "description",
                    "title",
                    "default"
                ):
                    node.pop(key, None)

            node.pop("default", None)

            if (node.get("type") == "object" and "properties" in node):
                node["additionalProperties"] = False
                node["required"] = list(node["properties"])

            for key in (
                "properties",
                "$defs",
                "definitions"
            ):
                for child in node.get(key, {}).values():
                    make_strict(child)

            for key in (
                "items",
                "additionalProperties",
                "not"
            ):
                make_strict(node.get(key))

            for key in (
                "anyOf",
                "oneOf",
                "allOf",
                "prefixItems"
            ):
                for child in node.get(key, []):
                    make_strict(child)
        make_strict(schema)

        return schema


class SecurityTestResults(BaseModel):
    """전체 보안 테스트 결과"""
    model_config = ConfigDict(extra="forbid")

    sca_results: TestResults
    static_results: TestResults
    dynamic_results: TestResults


def load_checklist(path: Path) -> TestChecklist:
    """JSON 체크리스트 로딩 및 ID 중복 검사"""
    checklist = TestChecklist.model_validate_json(path.read_text(encoding="utf-8"))

    ids = [
        item.id
        for item in checklist.items
    ]

    if len(ids) != len(set(ids)):
        raise ValueError("체크리스트에 중복된 ID가 있습니다.")

    return checklist


def validate_results(
    data: dict,
    checklist: TestChecklist
) -> TestResults:
    """검사 결과의 ID, 누락 및 근거 검증"""
    results = TestResults.model_validate(data)

    expected = {
        item.id: item
        for item in checklist.items
    }
    result_map = {}

    for result in results.results:
        if result.id not in expected:
            raise ValueError(f"정의되지 않은 검사 ID: {result.id}")
        if result.id in result_map:
            raise ValueError(f"중복된 검사 결과 ID: {result.id}")

        # 체크리스트의 원래 검사 항목명 유지
        result.test_name = expected[result.id].test_name

        # 근거가 없는 PASS 또는 FAIL 방지
        if result.status in (
            TestStatus.PASS,
            TestStatus.FAIL
        ):
            valid_evidence = any(
                evidence.evidence_type != EvidenceType.NONE
                and evidence.source.strip()
                and evidence.observation.strip()
                for evidence in result.evidence
            )

            if not valid_evidence:
                result.status = TestStatus.NOT_TESTED
                result.note = "유효한 검사 근거가 부족합니다."

        result_map[result.id] = result

    ordered_results = []

    for item in checklist.items:
        if item.id in result_map:
            ordered_results.append(result_map[item.id])
        else:
            ordered_results.append(
                TestResult(
                    id=item.id,
                    test_name=item.test_name,
                    input_action="-",
                    expected_result=item.description,
                    actual_result="검사 결과 없음",
                    status=TestStatus.NOT_TESTED,
                    note="검사 결과 누락",
                    evidence=[]
                )
            )

    return TestResults(results=ordered_results)