"""대화형 작업 세션: 화면(터미널/웹)과 상관없이 쓸 수 있는 핵심 로직.

한 세션 = 폴더 하나(session.json + 단계별 JSON + 코드). 화면(chat.py)은 이 클래스의 메서드를 부르고 결과를 보여 주기만 한다.
웹 서버로 감쌀 때도 이 클래스를 그대로 쓴다.

단계(stage): new → planning(기획서 빈칸 채우기) → spec(기술 명세, 사람이 답할 질문) → work_plan(승인) → code → revise(수정 대화)
사용자가 대화로 정한 내용은 decisions에 쌓이고, 이후 단계의 실행 계약(<execution_contract>)에 '결정 사항'으로 들어간다.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from build import stack_text
from code_generator import plan_work, revise_code, write_code
from extractor import ExtractionError, extract_planning_doc, missing_fields, update_planning_doc
from readers import load_screen_plan, read_input
from schema import diff_docs
from spec_generator import assign_feature_ids, derive_acceptance_criteria, generate_tech_spec

STAGES = ["new", "planning", "spec", "work_plan", "code", "revise"]
ACCEPT_WORDS = {"", "ok", "okay", "y", "yes", "ㅇㅇ", "네", "예", "좋아", "제안대로", "그대로"}
MAX_QUESTIONS = 8


def planning_questions(plan: dict[str, Any], limit: int = MAX_QUESTIONS) -> list[dict[str, str]]:
    """기획서에서 값이 비어 있는(null) 항목을 질문으로 바꾼다. 빈 목록([])은 '없음'일 수 있어 묻지 않는다."""
    paths = [p for p in missing_fields(plan) if not p.endswith("[]")]
    return [{"path": p, "question": f"'{p}' 항목이 비어 있습니다. 어떻게 할까요?"} for p in paths[:limit]]


class Session:
    def __init__(self, folder: str, *, client: Any = None, model: str | None = None) -> None:
        self.dir = Path(folder)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.kw = {"client": client, "model": model}
        self.state: dict[str, Any] = {
            "stage": "new", "plan": None, "spec": None, "work_plan": None, "decisions": [], "answered": [],
            "ui_doc": None, "design_dir": None, "stack": None, "test_command": None, "history": [],
        }
        if self.path.is_file():
            self.state.update(json.loads(self.path.read_text(encoding="utf-8")))

    # ---------- 저장/불러오기 ----------
    @property
    def path(self) -> Path:
        return self.dir / "session.json"

    @property
    def workspace(self) -> str:
        return str(self.dir / "project")

    def save(self) -> None:
        self.path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for name in ("plan", "spec", "work_plan"):  # 사람이 열어 보기 쉽게 단계별 파일도 남긴다
            if self.state.get(name) is not None:
                fname = {"plan": "planning.json", "spec": "tech_spec.json", "work_plan": "work_plan.json"}[name]
                (self.dir / fname).write_text(json.dumps(self.state[name], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _log(self, kind: str, text: str) -> None:
        self.state["history"].append({"kind": kind, "text": text})

    # ---------- 공통 재료 ----------
    @property
    def stage(self) -> str:
        return self.state["stage"]

    def _need(self, key: str, stage: str) -> Any:
        if self.state.get(key) is None:
            raise ExtractionError(f"아직 {stage} 단계가 끝나지 않았습니다.")
        return self.state[key]

    def criteria(self) -> list[dict[str, Any]]:
        return derive_acceptance_criteria(self._need("plan", "기획서 추출"))

    def stack(self) -> str | None:
        return self.state["stack"] or stack_text(self._need("plan", "기획서 추출"))

    def contract(self) -> str | None:
        """기획서의 실행 방법 + 대화로 정한 결정 사항."""
        base = (self._need("plan", "기획서 추출").get("release_scope") or {}).get("access_install_and_run")
        lines = [f"- {d}" for d in self.state["decisions"]]
        parts = [base] if base else []
        if lines:
            parts.append("대화로 정한 결정 사항 (기획서보다 우선):\n" + "\n".join(lines))
        return "\n\n".join(parts) or None

    def _ctx(self) -> dict[str, Any]:
        return dict(
            acceptance_criteria=self.criteria() or None,
            screen_plan=load_screen_plan(self.state["ui_doc"], self.state["design_dir"]),
            tech_stack=self.stack(),
            execution_contract=self.contract(),
        )

    # ---------- 1) 시작: 문서 → 기획서 ----------
    def start(self, doc: str, *, ui_doc: str | None = None, design_dir: str | None = None,
              stack: str | None = None, test_command: list[str] | None = None) -> list[dict[str, str]]:
        """문서를 읽어 기획서를 추출하고, 비어 있는 항목을 질문으로 돌려준다."""
        self.state.update(ui_doc=ui_doc, design_dir=design_dir, stack=stack, test_command=test_command)
        plan = extract_planning_doc(read_input(doc), **self.kw)
        self.state.update(plan=plan, stage="planning")
        self._log("system", f"문서 읽기: {doc}")
        self.save()
        return self.questions()

    def questions(self) -> list[dict[str, str]]:
        return planning_questions(self._need("plan", "기획서 추출"))

    def answer_planning(self, text: str) -> list[tuple[str, Any, Any]]:
        """사용자의 말(여러 항목을 한꺼번에 답해도 됨)을 기획서에 반영하고 바뀐 항목을 돌려준다."""
        old = self._need("plan", "기획서 추출")
        asked = "\n".join(f"- {q['path']}" for q in self.questions())
        instruction = f"{text}\n\n(참고: 지금 비어 있는 항목 중 일부)\n{asked}" if asked else text
        new = update_planning_doc(old, instruction, **self.kw)
        changes = diff_docs(old, new)
        self.state["plan"] = new
        self._log("user", text)
        self.save()
        return changes

    # ---------- 2) 기술 명세와 사람이 답할 질문 ----------
    def make_spec(self, *, trace: list | None = None) -> tuple[dict[str, Any], list[str]]:
        plan = self._need("plan", "기획서 추출")
        if not assign_feature_ids(plan):
            raise ExtractionError("이번 출시에 포함된 기능이 없습니다. 기획서의 기능 목록을 먼저 채우세요.")
        if not self.stack():
            raise ExtractionError("기술 스택을 알 수 없습니다. 기획서의 '사용 기술'을 채우거나 --stack으로 알려 주세요.")
        spec, problems = generate_tech_spec(plan, previous=self.state["spec"], trace=trace, **self._ctx(), **self.kw)
        self.state.update(spec=spec, stage="spec", work_plan=None)
        self.save()
        return spec, problems

    def open_questions(self) -> list[dict[str, Any]]:
        """아직 답하지 않은 '사람이 답할 질문'. index는 명세 안의 위치다."""
        spec = self._need("spec", "기술 명세")
        done = set(self.state["answered"])
        return [{"index": i, **q} for i, q in enumerate(spec["open_questions"]) if q["question"] not in done]

    def answer_open_question(self, index: int, answer: str) -> str:
        """질문 하나에 답한다. 빈 답/'ok'/'제안대로'는 제안(proposal)을 받아들인다. 결정 문장을 돌려준다."""
        q = self._need("spec", "기술 명세")["open_questions"][index]
        a = answer.strip()
        if a.lower() in ACCEPT_WORDS:
            if not q.get("proposal"):
                raise ExtractionError("이 질문에는 제안이 없습니다. 답을 직접 입력하세요.")
            a = q["proposal"]
        decision = f"[{q['feature_id']}/{q['axis']}] {q['question']} → {a}"
        self.state["decisions"].append(decision)
        self.state["answered"].append(q["question"])
        self._log("user", decision)
        self.save()
        return decision

    def skip_open_question(self, index: int) -> None:
        """답하지 않고 넘어간다 (코드에는 TODO(결정 필요)로 남는다)."""
        q = self._need("spec", "기술 명세")["open_questions"][index]
        self.state["answered"].append(q["question"])
        self.save()

    # ---------- 3) 작업 계획과 승인 ----------
    def make_work_plan(self, feedback: str | None = None) -> tuple[dict[str, Any], list[str]]:
        """작업 계획을 만든다. feedback이 있으면 결정 사항으로 기록하고 다시 만든다 (파일 범위를 고치고 싶을 때)."""
        if feedback:
            self.state["decisions"].append(f"작업 계획 요청: {feedback}")
        wp, problems = plan_work(self._need("spec", "기술 명세"), self.state["plan"], **self._ctx(), **self.kw)
        self.state.update(work_plan=wp, stage="work_plan")
        self.save()
        return wp, problems

    # ---------- 4) 코드 작성 ----------
    def write(self, *, trace: list | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        wp = self._need("work_plan", "작업 계획")
        result, report = write_code(
            wp, self.state["spec"], self.state["plan"], self.workspace,
            test_command=self.state["test_command"], trace=trace, **self._ctx(), **self.kw,
        )
        self.state["stage"] = "revise"
        self._log("system", "코드 작성: " + result.get("summary", ""))
        self.save()
        return result, report

    # ---------- 5) 대화로 코드 수정 ----------
    def revise(self, request: str, *, trace: list | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        result, report = revise_code(
            request, self._need("spec", "기술 명세"), self.state["plan"], self.workspace,
            test_command=self.state["test_command"], trace=trace, **self._ctx(), **self.kw,
        )
        self._log("user", f"수정 요청: {request}")
        self._log("system", "수정: " + result.get("summary", ""))
        self.save()
        return result, report

    def status(self) -> dict[str, Any]:
        s = self.state
        return {
            "stage": s["stage"],
            "planning_missing": len(planning_questions(s["plan"], 10**6)) if s["plan"] else None,
            "open_questions": len(self.open_questions()) if s["spec"] else None,
            "decisions": len(s["decisions"]),
            "has_work_plan": s["work_plan"] is not None,
        }
