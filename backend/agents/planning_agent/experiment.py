"""Run a provider/model comparison using the preserved planning workflow."""
from planning_agent import PlanningProcessor
from providers.factory import create_experiment_extractor


class ExperimentPlanningProcessor(PlanningProcessor):
    def _create_extractor(self, provider):
        return create_experiment_extractor(provider)


def main(argv=None, *, extract=None) -> int:
    from main import _run_cli

    return _run_cli(argv, extract=extract, processor_builder=ExperimentPlanningProcessor, experimental=True)


if __name__ == '__main__':
    raise SystemExit(main())
