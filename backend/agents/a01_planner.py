"""A01 기획: 옆 폴더 planning_agent(팀원 코드)를 Orbit의 plan() 약속(agents/schemas.py)에 맞춰 부른다 (최소판).

planning_agent는 입력을 하나씩 받고 자기 상태를 파일에 저장하는 에이전트다.
Orbit은 매번 대화 전체를 넘기므로, 지난번까지 넘긴 메시지 다음 것만 turn()으로 넘긴다.
상태는 data/planning_agent/projects/p{프로젝트 id}.json 에 쌓인다.
"""

import importlib.util
import json
import shutil
import sys
from hashlib import sha256
from pathlib import Path

import config

AGENT_DIR = Path(__file__).resolve().parent / "planning_agent"
STATE_ROOT = config.DATA_DIR / "planning_agent"

# 에이전트 코드는 planning_agent 폴더를 import 시작점으로 쓴다 (from core... import).
# 뒤에 붙여서 이름이 같으면 Orbit 모듈이 먼저 잡히게 한다.
sys.path.append(str(AGENT_DIR))
# 에이전트 main.py는 Orbit main.py와 이름이 같아 다른 이름으로 불러온다
_spec = importlib.util.spec_from_file_location("planning_agent_main", AGENT_DIR / "main.py")
agent = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(agent)
TEMPLATE = agent.Template(AGENT_DIR / "templates" / "planning-template.json")


def _pending(project) -> list:
    """에이전트가 처리하지 못하고 보류해 둔 입력 목록"""
    return [r for r in project.read().input_requests if r.status == "pending"]

def _answer_text(project, body: str, question: str | None) -> str:
    """답변에 질문을 붙인다. 답만 넘기면 에이전트가 "네" 같은 짧은 답을 자기 첫 질문에 대한 답으로 본다."""
    if not question:
        return body
    state = project.read()
    for q in [*state.questions, *state.deferred_questions]:
        if agent.question_text(state, q) == question:
            return f"{q.id}: {body}"  # 에이전트가 정한 답변 형식
    return f"질문: {question}\n답변: {body}"

def _document(body: str):
    """화면에서 올린 명세서 글을 에이전트가 받는 TXT 파일 모양으로 바꾼다 (원문 그대로, UTF-8)"""
    raw = body.encode("utf-8")
    return agent.DocumentInput(text=body.strip(), name="요구사항_명세서.txt", raw=raw,
                               evidence_offset=len(body) - len(body.lstrip()))

# 화면이 있는 서비스로 보는 말 (제공 환경·프로젝트 유형·기술 스택에서 찾는다)
UI_WORDS = ("웹", "앱", "모바일", "브라우저", "화면", "프론트", "web", "app", "mobile", "browser",
            "frontend", "react", "vue", "angular", "svelte", "next", "flutter", "android", "ios")

def _has_ui(planning: dict) -> bool:
    """화면이 있는 서비스인지. 화면 목록이 비어도 제공 환경·유형·기술 스택으로 판단한다"""
    if (planning.get("user_experience") or {}).get("screens"):
        return True
    rs = planning.get("release_scope") or {}
    texts = [*(rs.get("supported_platforms") or []), rs.get("project_type") or ""]
    texts += [f"{t.get('area') or ''} {t.get('choice') or ''}" for t in rs.get("tech_stack") or []]
    joined = " ".join(str(t) for t in texts).lower()
    return any(w in joined for w in UI_WORDS)

def _state_files(pid: int) -> list[Path]:
    """기획서 상태를 이루는 파일: 에이전트 상태, 요구사항·규칙 출력, 기획서 PDF와 그 기록.

    커서(p{id}.orbit.json)는 넣지 않는다. 되돌린 뒤에도 취소한 메시지를 다시 넘기지 않아야 하기 때문이다.
    """
    out = STATE_ROOT / "outputs"
    return [STATE_ROOT / "projects" / f"p{pid}.json",
            *(out / f"p{pid}_{name}" for name in ("requirements.json", "rules.json", "planning.pdf", "planning.review.json"))]


def _kept_dir(pid: int) -> Path:
    return STATE_ROOT / "confirmed" / f"p{pid}"


def keep_confirmed(pid: int) -> None:
    """G1 확정 때 부른다. 지금 상태를 확정본으로 보관해, 변경 요청을 취소하면 여기로 되돌린다."""
    kept = _kept_dir(pid)
    shutil.rmtree(kept, ignore_errors=True)
    kept.mkdir(parents=True)
    for f in _state_files(pid):
        if f.exists():
            shutil.copy2(f, kept / f.name)


def restore_confirmed(pid: int) -> None:
    """변경 요청을 취소할 때 부른다. 보관한 확정본 상태로 되돌린다 (확정 때 없던 파일은 지운다)."""
    kept = _kept_dir(pid)
    if not (kept / f"p{pid}.json").exists():
        raise Exception("보관한 확정본 상태가 없어 되돌릴 수 없습니다. 이 기능을 넣기 전에 확정한 기획서입니다.")
    for f in _state_files(pid):
        if (kept / f.name).exists():
            shutil.copy2(kept / f.name, f)
        else:
            f.unlink(missing_ok=True)


def plan(inp: dict) -> dict:
    pid = inp["project_id"]
    project = agent.Project(STATE_ROOT, f"p{pid}", TEMPLATE, agent.build_processor(TEMPLATE))

    # 지난번까지 넘긴 메시지 다음 것만 넘긴다
    cursor = STATE_ROOT / "projects" / f"p{pid}.orbit.json"
    last = json.loads(cursor.read_text(encoding="utf-8"))["last"] if cursor.exists() else 0
    # 변경 요청으로 남긴 메시지는 건너뛴다. 지금 처리할 변경 요청 글은 아래에서 change_request로 한 번만 넘긴다
    # (메시지로도 넘기면 같은 글이 두 번 들어가고, 실패해 반려된 변경 요청이 다음 변경 요청 때 다시 넘어가 또 실패한다)
    new = [m for m in inp["messages"] if m["sender"] == "user" and m["id"] > last and not m.get("change_request")]
    if not new and not inp.get("change_request"):
        raise Exception("새로 반영할 메시지가 없습니다.")

    # (메시지 id, 글, 답한 질문, 종류) 순서. 변경 요청은 id와 질문이 없다
    items = [(m["id"], m["body"], m.get("answers_question"), m.get("kind")) for m in new]
    # 실패한 명세서를 다시 올리면 앞 명세서도 함께 넘어온다. 마지막 명세서만 넘긴다
    # (앞 것까지 넘기면 뒤 명세서 전체가 변경 요청 글로 들어간다)
    docs = [i for i, it in enumerate(items) if it[3] == "description"]
    items = [it for i, it in enumerate(items) if it[3] != "description" or i == docs[-1]]
    if inp.get("change_request"):
        items.append((None, inp["change_request"], None, "change_request"))
    reply = ""
    for mid, body, question, kind in items:
        st = project.read()
        # 명세서를 아직 등록하지 않았거나, 등록은 했지만 첫 분석이 끝나지 않은 상태에서 명세서를 다시 올렸다
        first = kind == "description" and (st.initial_input_status == "not_received" or (
            st.initial_input_status == "accepted" and st.initial_analysis_status != "completed"))
        # 에이전트는 첫 요구사항을 TXT 파일(DocumentInput)로만 받는다. 글로 넘기면 등록하지 않고 안내만 돌려준다
        # (이미 등록한 것과 같은 파일이면 에이전트가 첫 분석만 다시 한다)
        text = _document(body) if first else _answer_text(project, body, question)
        before = _pending(project)
        # user_facing=True: 개발자용 반말·명령어 안내 대신 사용자용 문장으로 답한다. 모델 오류는 예외 → Orbit이 실패로 기록
        reply = project.turn(text, user_facing=True)
        st = project.read()
        if st.initial_input_status == "not_received" or (
                st.initial_input_status == "accepted" and st.initial_analysis_status != "completed"):
            # 양식이 맞지 않아 등록되지 않았거나, 첫 분석이 끝나지 않았다 (모델 오류 등).
            # 빈 기획서를 만들지 않고 실패로 알려, 화면에서 명세서를 다시 올리게 한다
            raise Exception(reply.strip() or "요구사항 명세서를 분석하지 못했습니다.")
        # 에이전트가 예외 없이 '처리 못 한 입력'으로만 남긴 경우도 실패로 본다 (같은 글이 이미 보류 중이면 새로 쌓이지 않는다)
        digest = sha256((text if isinstance(text, str) else text.text).strip().encode("utf-8")).hexdigest()
        failed = [r for r in _pending(project) if r.id not in {b.id for b in before} or r.digest == digest]
        if failed:
            raise Exception("기획서에 반영하지 못한 메시지가 있습니다: " + (failed[0].reason or "원인 미상"))
        # 메시지 하나를 반영할 때마다 커서를 옮겨, 중간에 실패해도 앞 메시지를 다시 반영하지 않게 한다
        if mid is not None:
            cursor.write_text(json.dumps({"last": mid}), encoding="utf-8")

    state = project.read()  
    planning = TEMPLATE.export(state)
    return {
        "planning": planning,
        # 기능 안의 done_criteria(문장 목록이라고 가정) → Orbit 완료 조건. ID는 AC-<기능번호>-<순번>
        "criteria": [
            {"id": f"AC-{f['id'].split('-')[-1]}-{j:02d}", "feature_id": f["id"], "kind": "정상",
             "condition": str(c), "source": f"release_scope.features[{i}].done_criteria",
             # 출시 범위 밖 기능의 조건은 필수가 아니다 (A04가 검사하지 않으므로 필수면 배포 전 검사를 통과할 수 없다)
             "origin": "명시", "required": f.get("included_in_release", True) is not False}
            for i, f in enumerate(planning["release_scope"]["features"]) if f.get("id")
            for j, c in enumerate(f.get("done_criteria") or [], 1)
        ],
        # '[필수확인:'으로 시작하거나 값이 충돌한 질문은 필수 (답하기 전에는 G1 확정 불가)
        "questions": [
            {"body": agent.question_text(state, q), "field_path": q.target.path if q.target else None,
             "required": q.kind == "conflict" or (q.text or "").startswith("[필수확인:")}
            for q in state.questions
        ],
        "evidence": [],  # 나중에: 근거 → 메시지 번호 연결
        "brief_markdown": "```json\n" + json.dumps(planning, ensure_ascii=False, indent=2) + "\n```",  # 나중에: 기획서 본문
        "reply": reply,
        "has_ui": _has_ui(planning),
    }
