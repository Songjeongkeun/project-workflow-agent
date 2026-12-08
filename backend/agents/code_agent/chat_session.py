"""대화형 작업 세션: 화면(터미널/웹)과 상관없이 쓸 수 있는 핵심 로직.

한 세션 = 폴더 하나(session.json + 단계별 JSON + 코드). 화면(chat.py)은 이 클래스의 메서드를 부르고 결과를 보여 주기만 한다.
웹 서버로 감쌀 때도 이 클래스를 그대로 쓴다.

단계(stage): new → planning(기획서 빈칸 채우기) → spec(기술 명세, 사람이 답할 질문) → work_plan(승인) → code → revise(수정 대화)
사용자가 대화로 정한 내용은 decisions에 쌓이고, 이후 단계의 실행 계약(<execution_contract>)에 '결정 사항'으로 들어간다.

처음 한 번은 문서 전체를 읽어 처음부터 끝까지 만든다. 그 뒤 대화로 고칠 때는 바뀐 부분만 처리한다:
  기획서는 '패치'(바뀐 항목만)로 고치고, 확정(locked)한 항목을 덮어쓰려 하면 사용자에게 다시 묻는다.
  기술 명세와 작업 계획은 영향받은 기능(stale_features)만 다시 만들어 끼워 넣고, 코드는 그 기능 관련 부분만 고친다.
  안전하게 끼워 넣을 수 없으면 전체를 다시 만든다.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from build import stack_text
from code_generator import plan_work, revise_code, write_code
from extractor import ExtractionError, extract_planning_doc, missing_fields
from partial import FULL, affected_features, regenerate_spec, replan_work
from plan_patch import patch_planning_doc
from question_writer import write_questions
from readers import load_screen_plan, read_input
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
            "locked": [],                                   # 사용자가 대화로 정한 기획서 항목 경로
            "pending_locked": [],                           # 확정 항목을 덮어쓰려는 변경 (사용자 확인 대기)
            "stale": {"spec": [], "work_plan": [], "code": []},        # 다시 만들어야 하는 기능 ID
            "full_stale": {"spec": False, "work_plan": False, "code": False},
            "code_changes": [],                             # 코드에 아직 반영 안 한 기획 변경 목록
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

    def planning_prompts(self) -> list[dict[str, Any]]:
        """비어 있는 항목을 사람이 알아듣는 질문으로 돌려준다: [{paths, question}]. 빈 항목이 같으면 이전에 만든 질문을 다시 쓴다."""
        paths = [q["path"] for q in self.questions()]
        cache = self.state.get("asked") or {}
        if cache.get("paths") != paths:
            items = write_questions(self._need("plan", "기획서 추출"), paths, **self.kw)
            self.state["asked"] = {"paths": paths, "items": items}
            self.save()
        return self.state["asked"]["items"]

    def answer_planning(self, text: str, *, force: bool = False) -> dict[str, Any]:
        """사용자의 말(여러 항목을 한꺼번에 답해도 됨)을 기획서에 '바뀐 항목만' 반영한다.

        반환: {"applied": [(경로, 이전, 새)], "locked": [(경로, 이전, 새)](확정 항목이라 확인 필요), "rejected": [(경로, 이유)]}
        locked가 있으면 confirm_overwrites()로 덮어쓰거나 discard_overwrites()로 버린다.
        기술 명세/작업 계획/코드가 이미 있으면 영향받은 기능을 stale로 표시한다 (refresh_*로 그 기능만 다시 만든다).
        """
        old = self._need("plan", "기획서 추출")
        shown = (self.state.get("asked") or {}).get("items") or []
        asked = [f"{q['question']}  [{', '.join(q['paths'])}]" for q in shown] or [q["path"] for q in self.questions()]
        res = patch_planning_doc(old, text, empty_fields=asked, locked=set(self.state["locked"]), force=force, **self.kw)
        self._log("user", text)
        self._commit_plan(old, res)
        self.state["pending_locked"] = res["locked_items"]
        self.save()
        return {k: res[k] for k in ("applied", "locked", "rejected")}

    def confirm_overwrites(self) -> dict[str, Any]:
        """확정한 항목을 덮어쓰겠다는 사용자의 확인을 받은 뒤, 보류했던 변경을 적용한다."""
        from plan_patch import apply_patch

        items = self.state["pending_locked"]
        if not items:
            return {"applied": [], "locked": [], "rejected": []}
        old = self._need("plan", "기획서 추출")
        res = apply_patch(old, items, force=True)
        self._commit_plan(old, res)
        self.state["pending_locked"] = []
        self.save()
        return {k: res[k] for k in ("applied", "locked", "rejected")}

    def discard_overwrites(self) -> None:
        self.state["pending_locked"] = []
        self.save()

    def _commit_plan(self, old: dict[str, Any], res: dict[str, Any]) -> None:
        paths = [p for p, _, _ in res["applied"]]
        self.state["plan"] = res["doc"]
        for p in paths:
            if p not in self.state["locked"]:
                self.state["locked"].append(p)
        if not paths:
            return
        hit = affected_features(old, res["doc"], paths)
        has = {"spec": self.state["spec"] is not None, "work_plan": self.state["work_plan"] is not None,
               "code": self.state["stage"] == "revise"}
        for step, exists in has.items():
            if not exists:
                continue
            if hit == FULL:
                self.state["full_stale"][step] = True
            else:
                self.state["stale"][step] = sorted(set(self.state["stale"][step]) | hit)
        if has["code"]:
            self.state["code_changes"] += [f"{p}: {o!r} → {n!r}" for p, o, n in res["applied"]]

    def stale_summary(self) -> dict[str, Any]:
        """다시 만들어야 하는 단계와 기능 (화면에 '명세 갱신 필요' 등을 보여 줄 때 쓴다)."""
        return {k: ("전체" if self.state["full_stale"][k] else self.state["stale"][k]) for k in ("spec", "work_plan", "code")
                if self.state["full_stale"][k] or self.state["stale"][k]}

    # ---------- 2) 기술 명세와 사람이 답할 질문 ----------
    def make_spec(self, *, trace: list | None = None) -> tuple[dict[str, Any], list[str]]:
        plan = self._need("plan", "기획서 추출")
        if not assign_feature_ids(plan):
            raise ExtractionError("이번 출시에 포함된 기능이 없습니다. 기획서의 기능 목록을 먼저 채우세요.")
        if not self.stack():
            raise ExtractionError("기술 스택을 알 수 없습니다. 기획서의 '사용 기술'을 채우거나 --stack으로 알려 주세요.")
        spec, problems = generate_tech_spec(plan, previous=self.state["spec"], trace=trace, **self._ctx(), **self.kw)
        self.state["spec"] = spec
        self.state["stale"]["spec"], self.state["full_stale"]["spec"] = [], False
        if self.state["work_plan"] is not None:
            self.state["full_stale"]["work_plan"] = True        # 명세 전체가 새로 나왔으니 작업 계획도 다시 봐야 함
        if self.state["stage"] in ("new", "planning", "spec"):
            self.state["stage"] = "spec"
        self.save()
        return spec, problems

    def refresh_spec(self, *, trace: list | None = None) -> tuple[dict[str, Any], list[str], str]:
        """바뀐 기능의 명세만 다시 만든다. 안전하지 않으면 전체를 다시 만든다. 반환: (명세, 남은 문제, "부분"|"전체")."""
        st = self.state
        if st["spec"] is None or st["full_stale"]["spec"]:
            return (*self.make_spec(trace=trace), "전체")
        stale = set(st["stale"]["spec"])
        if not stale:
            return st["spec"], [], "부분"
        current = {f["id"] for f in assign_feature_ids(st["plan"])}
        out = regenerate_spec(st["spec"], st["plan"], stale & current, ctx=self._ctx(), removed=stale - current, **self.kw)
        if out is None:
            return (*self.make_spec(trace=trace), "전체")
        spec, problems = out
        st["spec"] = spec
        st["stale"]["spec"] = []
        if st["work_plan"] is not None:
            st["stale"]["work_plan"] = sorted(set(st["stale"]["work_plan"]) | stale)
        if st["stage"] == "revise":
            st["stale"]["code"] = sorted(set(st["stale"]["code"]) | stale)
        self.save()
        return spec, problems, "부분"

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
        if q["feature_id"] not in self.state["stale"]["spec"]:
            self.state["stale"]["spec"] = sorted(self.state["stale"]["spec"] + [q["feature_id"]])   # 결정을 명세에 반영해야 함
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
        self.state["work_plan"] = wp
        self.state["stale"]["work_plan"], self.state["full_stale"]["work_plan"] = [], False
        if self.state["stage"] != "revise":
            self.state["stage"] = "work_plan"
        else:
            self.state["full_stale"]["code"] = True
        self.save()
        return wp, problems

    def refresh_work_plan(self) -> tuple[dict[str, Any], list[str], str]:
        """바뀐 기능의 작업만 다시 계획한다. 안전하지 않으면 전체를 다시 계획한다. 반환: (계획, 남은 문제, "부분"|"전체")."""
        st = self.state
        if st["work_plan"] is None or st["full_stale"]["work_plan"]:
            return (*self.make_work_plan(), "전체")
        stale = set(st["stale"]["work_plan"])
        if not stale:
            return st["work_plan"], [], "부분"
        current = {f["id"] for f in assign_feature_ids(st["plan"])}
        out = replan_work(st["work_plan"], st["spec"], st["plan"], stale & current, ctx=self._ctx(), removed=stale - current, **self.kw)
        if out is None:
            return (*self.make_work_plan(), "전체")
        wp, problems = out
        st["work_plan"] = wp
        st["stale"]["work_plan"] = []
        if st["stage"] == "revise":
            st["stale"]["code"] = sorted(set(st["stale"]["code"]) | stale)
        self.save()
        return wp, problems, "부분"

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

    def sync_code(self, *, trace: list | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        """기획/명세가 바뀐 기능에 해당하는 코드만 고친다 (revise를 자동 요청문으로 부른다)."""
        st = self.state
        feats = "전체" if st["full_stale"]["code"] else ", ".join(st["stale"]["code"])
        if not feats and not st["code_changes"]:
            raise ExtractionError("코드에 반영할 기획 변경이 없습니다.")
        changes = "\n".join(f"- {c}" for c in st["code_changes"]) or "- (기술 명세/작업 계획이 바뀜)"
        request = (f"기획서와 기술 명세가 바뀌었습니다. 바뀐 기능: {feats}\n변경 내용:\n{changes}\n"
                   "현재 <tech_spec>과 <confirmed_plan>에 맞게, 바뀐 기능과 관련된 코드와 테스트만 고치세요. 나머지는 그대로 두세요.")
        out = self.revise(request, trace=trace)
        st["stale"]["code"], st["full_stale"]["code"], st["code_changes"] = [], False, []
        self.save()
        return out

    def status(self) -> dict[str, Any]:
        s = self.state
        return {
            "stage": s["stage"],
            "planning_missing": len(planning_questions(s["plan"], 10**6)) if s["plan"] else None,
            "open_questions": len(self.open_questions()) if s["spec"] else None,
            "decisions": len(s["decisions"]),
            "has_work_plan": s["work_plan"] is not None,
            "stale": self.stale_summary(),
            "locked": len(s["locked"]),
        }
