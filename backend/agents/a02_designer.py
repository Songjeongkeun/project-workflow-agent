import json
import logging
import sys
from pathlib import Path

import config

AGENT_DIR = Path(__file__).resolve().parent / "design_agent"
STATE_DIR = config.DATA_DIR / "design_agent"

sys.path.append(str(AGENT_DIR))
import design_exporter
import figma_runner
import llm_client
import validator
from schemas import PlanningInput, ScreenPlan

figma_runner.REGISTRY_DIR = STATE_DIR / "figma_projects"

log = logging.getLogger(__name__)

def _plan_path(pid: int) -> Path:
    return STATE_DIR / f"p{pid}_UI.json"

def _text_dir(pid: int) -> Path:
    """화면별 디자인 텍스트 폴더. design_exporter가 화면 계획 파일 이름(p{pid}_UI)으로 만든다. A03이 같은 위치를 읽는다."""
    return STATE_DIR / "design_context" / f"p{pid}_UI"

def _short(text: str, limit: int = 80) -> str:
    line = (str(text).strip().splitlines() or [""])[0].strip()
    return line if len(line) <= limit else line[:limit].rstrip() + "…"

def _export_design_text(path: Path, pid: int) -> tuple[int, list[str]]:
    """Figma 화면마다 디자인 컨텍스트를 뽑아 txt로 남기고, (남은 txt 수, 실패 이유 목록)을 돌려준다.

    지난번 글과 결과 기록이 섞이지 않게 먼저 지운다. 뽑지 못해도 A02는 멈추지 않는다 (A03은 화면 계획 JSON만 받는다).
    """
    folder = _text_dir(pid)
    result = folder / "design_result.json"   # design_exporter가 화면별 실패를 남기는 곳
    for old in [*folder.glob("*.txt"), result]:
        old.unlink(missing_ok=True)
    design_exporter.OUTPUT_DIR = folder.parent
    problems = []
    try:
        design_exporter.export_design_context(str(path))
    except Exception as e:
        log.exception("디자인 텍스트 추출 실패: %s", path.name)
        problems.append(_short(str(e) or type(e).__name__))
    if result.is_file():
        try:
            failures = json.loads(result.read_text(encoding="utf-8")).get("failures") or []
        except ValueError:
            failures = []
        problems += [f"{f.get('screen_id', '?')} {_short(f.get('error') or '이유 없음')}" for f in failures]
    return len(list(folder.glob("*.txt"))), problems

def _text_note(count: int, total: int, problems: list[str]) -> str:
    """A02 요약 끝에 붙일 디자인 텍스트 결과. 실패가 있으면 앞의 3개 이유까지 보인다."""
    note = f"디자인 텍스트 {count}/{total}개"
    if problems:
        note += ", 실패: " + "; ".join(problems[:3]) + (f" 외 {len(problems) - 3}개" if len(problems) > 3 else "")
    return f" ({note})"

def _style_file(pid: int) -> str | None:
    """화면 설계 단계에서 올린 디자인 기준 CSS (routers/runs.py의 style_path와 같은 위치). 없으면 None."""
    path = STATE_DIR / f"p{pid}_style.css"
    return str(path) if path.is_file() else None

def _make_scrren_plan(ctx: dict) -> ScreenPlan:
    """D01: 기획서 -> 화면 계획. 검증에 실패하면 예외를 생성"""
    project_id = f"P{ctx['project_id']}"
    planning  = PlanningInput.model_validate({**ctx["planning"], "project_id": project_id})
    plan = llm_client.generate_screen_plan_with_ai(planning, project_id=project_id)
    errors = validator.validate_screen_plan(planning, plan)

    if errors:
        raise Exception("화면 계획 검증 실패: " + "; ".join(errors))
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    _plan_path(ctx["project_id"]).write_text(plan.model_dump_json(indent=2), encoding="utf-8")
    return plan

def propose_scope(ctx: dict) -> dict:
    plan = _make_scrren_plan(ctx)
    # design_agent가 프로젝트 ID(P<번호>)별 폴더에 남기는 Figma 기록 (run_codex와 같은 위치)
    record = figma_runner.get_project_dir(f"P{ctx['project_id']}") / "registry.json"
    if record.exists():
        url = json.loads(record.read_text(encoding="utf-8"))["figma_file_url"]
        changes = "같은 화면 ID의 프레임은 고치고, 없는 화면은 새로 만든다."
    else:
        url = "(새 Figma Design 파일을 만든다.)"
        changes = "새 파일에 화면을 새로 만든다."
    return {
        "figma_file": url,
        "page": f"p{ctx['project_id']} 화면",
        "frames": [f"{s.screen_id} {s.name}" for s in plan.screens],
        "changes": changes
    }

def _revise(path: Path, request: str, css_file: str | None) -> str | None:
    """사람의 수정 요청을 기존 화면에 반영한다. 반영하지 못하면 이유를 돌려준다.

    실패해도 이미 만든 화면은 남아 있으므로 실행을 멈추지 않고, 이유를 알려 다시 요청받는다.
    """
    original = path.read_text(encoding="utf-8")
    try:
        plan = llm_client.revise_screen_plan(ScreenPlan.model_validate_json(original), request)
        figma_runner.write_json(path, plan.model_dump(mode="json"))
        figma_runner.run_codex(str(path), revision_request=request, css_file=css_file)
        return None
    except Exception as e:
        log.exception("화면 수정 요청 실패: %s", path.name)
        path.write_text(original, encoding="utf-8")
        return str(e) or type(e).__name__

def design(ctx: dict) -> dict:
    path = _plan_path(ctx["project_id"])
    # 마지막 G2 의견이 이번 수정 요청이다 (그 전 의견은 이미 반영했다)
    request = ctx["feedback"][-1].removeprefix("G2 반려: ") if ctx.get("feedback") else None
    css_file = _style_file(ctx["project_id"])
    problem = None
    if request and path.exists():
        problem = _revise(path, request, css_file)
    else:
        if not path.exists():
            _make_scrren_plan(ctx)
        figma_runner.run_codex(str(path), css_file=css_file)

    plan = ScreenPlan.model_validate_json(path.read_text(encoding="utf-8"))
    screens = [
        {"id": s.screen_id, "name": s.name, "figma_url": (s.design_ref or {}).get("figma_url")} for s in plan.screens
    ]
    missing = [s["id"] for s in screens if not s["figma_url"]]
    if problem:
        # Figma가 바뀌지 않았으므로 지난번 디자인 텍스트를 그대로 쓴다
        summary = f"요청을 반영하지 못했습니다: {problem}"
    else:
        if request:
            summary = "요청한 내용을 Figma 화면에 반영했습니다."
        else:
            summary = f"화면 {len(screens)}개 Figma 반영" + (f", 빠진 화면 {len(missing)}개" if missing else "")
        texts, text_problems = _export_design_text(path, ctx["project_id"])
        summary += _text_note(texts, len(screens), text_problems)
    return {
        "screen_plan": plan.model_dump(mode="json"),
        "screens": screens,
        "check": {"passed": not missing, "missing": missing},
        "summary": summary,
    }
