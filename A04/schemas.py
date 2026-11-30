import json
from typing import TypedDict, Literal, cast, Callable 


class AcceptanceCriterion(TypedDict):
    id: str                                # 완료 조건 ID
    feature_id: str                        # 연결된 기능 ID
    kind: Literal["정상", "실패", "경계"]    # 정상·실패·경계 중 하나
    condition: str                         # 확인해야 할 동작
    source: str                            # 근거가 된 기획 JSON의 필드 경로
    origin: Literal["명시", "추론", "미정"]  # 명시·추론·미정 중 하나
    required: bool                         # 필수 검사 여부

class TestPlanItem(TypedDict):
    ac_id: str
    method: Literal["API", "화면", "명령"]
    test_file: str
    test_name: str

class TestPlan(TypedDict):
    items: list[TestPlanItem]
    pending_ac_ids: list[str]

class TestDraft(TypedDict):
    ac_id: str
    test_file: str
    test_name: str
    code: str

TestStatus = Literal["pass", "fail", "not_run"]

def parse_acceptance_criterion(data: object) -> AcceptanceCriterion:
    if not isinstance(data, dict):
        raise ValueError("완료 조건은 JSON 객체여야 합니다.")

    for field in ("id", "feature_id", "condition", "source"):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field}는 비어 있지 않은 문자열이어야 합니다.")

    if data.get("kind") not in ("정상", "실패", "경계"):
        raise ValueError("kind는 정상, 실패, 경계 중 하나여야 합니다.")

    if data.get("origin") not in ("명시", "추론", "미정"):
        raise ValueError("origin은 명시, 추론, 미정 중 하나여야 합니다.")

    if not isinstance(data.get("required"), bool):
        raise ValueError("required는 True 또는 False여야 합니다.")

    return cast(AcceptanceCriterion, data)


def parse_acceptance_criteria(data: object) -> list[AcceptanceCriterion]:
    if not isinstance(data, list):
        raise ValueError("완료 조건 목록은 JSON 배열이어야 합니다.")

    criteria: list[AcceptanceCriterion]= []
    seen_ids: set[str] = set()

    for index, item in enumerate(data, start=1):
        try:
            criterion = parse_acceptance_criterion(item)
            ac_id = criterion["id"]

            if ac_id in seen_ids:
                raise ValueError(f"중복된 완료 조건 ID입니다. {ac_id}")
            
        except ValueError as e:
            raise ValueError(f"{index}번째 완료 조건: {e}") from e

        seen_ids.add(ac_id)
        criteria.append(criterion)

    return criteria






# if __name__ == "__main__":
#     raw_criteria = [
#         {
#             "id": "AC-002-01",
#             "feature_id": "FEAT-002",
#             "kind": "정상",
#             "condition": (
#                 "안내 페이지를 열면"
#                 "'점검 중 결재 문서 신규 작성 및 승인 불가' 안내가 표시된다."
#             ),
#             "source": "release_scope.features[1].behavior_and_value",
#             "origin": "명시",
#             "required": True
#         }
#     ]

#     criteria = parse_acceptance_criteria(raw_criteria)
#     criterion = criteria[0]

#     plan_item: TestPlanItem = {
#         "ac_id": criterion["id"],
#         "method": "화면",
#         "test_file": "tests/test_maintenance_notice.py",
#         "test_name": "test_AC_002_01_displays_maintenance_notice"
#     }

#     print(criterion["condition"])
#     print(plan_item)