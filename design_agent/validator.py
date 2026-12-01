
"""
화면 계획 JSON 검증
(Ex. 존재하지 않는 화면으로 이동하도록 설정되면 오류 生)
"""
from schemas import PlanningInput, ScreenPlan


def validate_screen_plan(
    planning: PlanningInput,
    screen_plan: ScreenPlan
) -> list[str]:
    """
    A01의 기획서와 A02 화면 계획의 기본 구조 및 참조 관계를 검증
    (UI 요소의 배치나 실제 Figma 레이어는 검증하지 않음)

    검증 항목:
    - 생성된 화면의 존재 여부
    - 화면 ID 및 화면명 존재 여부
    - 중복 화면 ID 존재 여부
    - 화면별 관련 기능 및 UI 요소 존재 여부
    - related_features가 출시 포함 기능 ID에 해당하는지 확인
    - next_screens가 실제 존재하는 화면 ID를 참조하는지 확인
    - 출시 포함 기능에 ID가 부여되어 있는지 확인
    - 기본 상태 및 중복 상태 확인
    - 화면 요소의 상태 참조 확인
    - 기획서에 명시된 출시 범위 화면 ID 누락 확인
    - 지원 플랫폼 일치 여부 확인
    - Figma 생성 이전 design_ref 설정 여부 확인
    """
    errors = []

    # 생성된 화면 존재 여부 확인
    if not screen_plan.screens:
        errors.append("생성된 화면이 없습니다.")

    # 출시 포함 기능 ID 추출
    feature_ids = {
        f.id
        for f in planning.release_scope.features
        if f.included_in_release is True and f.id
    }

    # 생성된 화면 ID 추출
    screen_ids = [
        s.screen_id for s in screen_plan.screens
    ]

    screen_id_set = set(screen_ids)

    # 중복 화면 확인
    if len(screen_ids) != len(screen_id_set):
        errors.append("중복된 화면 ID가 있습니다.")

    # 지원 플랫폼 일치 여부 확인
    if set(screen_plan.supported_platforms) != set(
        planning.release_scope.supported_platforms
    ):
        errors.append(
            "기획서와 화면 계획의 지원 플랫폼이 일치하지 않습니다."
        )

    # 화면별 검사
    for screen in screen_plan.screens:

        # 화면 ID 및 화면명 확인
        if not screen.screen_id.strip():
            errors.append("화면 ID가 비어 있습니다.")

        if not screen.name.strip():
            errors.append(
                f"{screen.screen_id}: 화면명이 비어 있습니다."
            )

        # 관련 기능 존재 여부 확인
        if not screen.related_features:
            errors.append(
                f"{screen.screen_id}: 관련 기능이 없습니다."
            )

        # 화면 요소 존재 여부 확인
        if not screen.elements:
            errors.append(
                f"{screen.screen_id}: 화면 요소가 없습니다."
            )

        # 출시 범위에 포함된 기능인지 확인
        for feature_id in screen.related_features:
            if feature_id not in feature_ids:
                errors.append(
                    f"{screen.screen_id}: "
                    f"출시 기능에 없는 ID {feature_id}"
                )

        # 화면 이동 대상 확인
        for target in screen.next_screens:
            if target not in screen_id_set:
                errors.append(
                    f"{screen.screen_id}: "
                    f"존재하지 않는 화면 {target}"
                )

        # 기본 상태 존재 여부 확인
        if "default" not in screen.states:
            errors.append(
                f"{screen.screen_id}: "
                "기본 상태(default)가 없습니다."
            )

        # 중복 상태 확인
        if len(screen.states) != len(set(screen.states)):
            errors.append(
                f"{screen.screen_id}: "
                "중복된 화면 상태가 있습니다."
            )

        # 빈 상태 확인
        if any(not state.strip() for state in screen.states):
            errors.append(
                f"{screen.screen_id}: "
                "비어 있는 화면 상태가 있습니다."
            )

        # 화면 요소 검사
        valid_states = set(screen.states)

        for element in screen.elements:

            # 화면 요소 유형 확인
            if not element.type.strip():
                errors.append(
                    f"{screen.screen_id}: "
                    "유형이 없는 화면 요소가 있습니다."
                )

            # 화면 요소 표시 문구 확인
            if not element.label.strip():
                errors.append(
                    f"{screen.screen_id}: "
                    "label이 비어 있는 화면 요소가 있습니다."
                )

            # 화면 요소의 상태 참조 확인
            if (
                element.state is not None
                and element.state not in valid_states
            ):
                errors.append(
                    f"{screen.screen_id}: "
                    f"요소 '{element.label}'의 "
                    f"state '{element.state}'가 "
                    "states 목록에 없습니다."
                )

        # D01 단계에서는 Figma 참조 정보가 없어야 함
        if screen.design_ref is not None:
            errors.append(
                f"{screen.screen_id}: "
                "Figma 생성 이전에 design_ref가 설정되어 있습니다."
            )

    # ID가 부여되지 않은 출시 기능 확인
    for feature in planning.release_scope.features:
        if feature.included_in_release is True:
            if not feature.id or not feature.id.strip():
                errors.append(
                    f"출시 기능 '{feature.name}'에 ID가 없습니다."
                )

    # 기획서에 명시된 출시 범위 화면 ID 확인
    required_screen_ids = {
        screen.id
        for screen in planning.user_experience.screens
        if screen.id
        and set(screen.related_features) & feature_ids
    }

    # 기존 화면 ID 누락 확인
    missing_screen_ids = required_screen_ids - screen_id_set

    for missing_id in sorted(missing_screen_ids):
        errors.append(
            f"기획서에 명시된 화면 ID "
            f"'{missing_id}'가 누락되었습니다."
        )

    return errors
