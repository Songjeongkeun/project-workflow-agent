# 기존 기획 흐름을 사용해 공급자와 모델의 비교 실험을 실행한다.
from planning_agent import PlanningProcessor
from providers.factory import create_experiment_extractor


class ExperimentPlanningProcessor(PlanningProcessor):
    def _create_extractor(self, provider):
        return create_experiment_extractor(provider)


# 실험용 인자를 처리하고 선택한 공급자로 비교 작업을 실행한다.
def main(argv=None, *, extract=None) -> int:
    from main import _run_cli

    return _run_cli(argv, extract=extract, processor_builder=ExperimentPlanningProcessor, experimental=True)


if __name__ == '__main__':
    raise SystemExit(main())
