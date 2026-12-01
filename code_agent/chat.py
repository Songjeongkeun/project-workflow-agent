"""터미널 대화형 작업: 기획서의 빈칸 → 사람이 답할 질문 → 작업 계획 승인 → 코드 작성 → 대화로 코드 수정.

    python chat.py --doc 기획서.pdf --ui-doc screen_plan.json --design-dir design_txt --session output/chat
    python chat.py --session output/chat            # 이전 대화 이어서 하기

대화 중 명령: /상태  /질문(다시 보기)  /다음(이 단계 끝내고 넘어가기)  /건너뛰기  /종료
      /기획수정 <말>  /명세갱신  /계획갱신  /코드반영   (어느 단계에서든 기획을 고치면 바뀐 기능만 다시 만듭니다)
단계마다 자유롭게 문장으로 답하면 됩니다 (예: "프로젝트 이름은 점검 안내, 담당자는 홍길동").
"""
from __future__ import annotations

import argparse
import shlex
import sys
from typing import Any, Callable

from chat_session import Session
from extractor import ExtractionError

HELP = ("명령: /상태  /질문  /다음  /건너뛰기  /종료\n"
        "      /기획수정 <말>  /명세갱신  /계획갱신  /코드반영   (기획을 고치면 바뀐 기능만 다시 만듭니다)\n"
        "그 외 입력은 현재 단계의 답/요청으로 처리합니다.")


def show_changes(res, out: Callable[[str], None]) -> None:
    applied = res["applied"]
    if not applied and not res["locked"]:
        out("  (바뀐 항목이 없습니다. 말씀을 기획서 항목과 연결하지 못했어요. 더 구체적으로 알려 주세요.)")
    for path, old, new in applied[:30]:
        out(f"  · {path}: {old!r} → {new!r}")
    if len(applied) > 30:
        out(f"  … 외 {len(applied) - 30}개")
    for path, reason in res["rejected"]:
        out(f"  ✗ 적용 못 함 {path}: {reason}")


def edit_plan(session: Session, text: str, ask, out) -> None:
    """기획서를 고친다. 이미 확정한 항목을 바꾸려 하면 사용자에게 다시 묻는다. 영향받은 단계는 갱신 필요로 표시된다."""
    res = session.answer_planning(text)
    show_changes(res, out)
    if res["locked"]:
        out("  ! 이미 정해 둔 항목을 바꾸려 합니다:")
        for path, old, new in res["locked"]:
            out(f"     {path}: {old!r} → {new!r}")
        if ask("  바꿀까요? [y/N] ").strip().lower() in ("y", "yes", "네", "예", "ㅇㅇ"):
            show_changes(session.confirm_overwrites(), out)
        else:
            session.discard_overwrites()
            out("  바꾸지 않았습니다.")
    stale = session.stale_summary()
    if stale:
        names = {"spec": "기술 명세(/명세갱신)", "work_plan": "작업 계획(/계획갱신)", "code": "코드(/코드반영)"}
        out("  다시 만들어야 할 곳: " + ", ".join(f"{names[k]} {v if v == '전체' else ' '.join(v)}" for k, v in stale.items()))


def show_report(report: dict[str, Any], out: Callable[[str], None]) -> None:
    for key, label in (("missing_files", "계획했지만 안 쓴 파일"), ("scope_violations", "범위 밖 쓰기 시도"),
                       ("ac_not_referenced", "완료 조건 미참조"), ("entry_warnings", "실행/README 경고")):
        for v in report.get(key) or []:
            out(f"  ✗ {label}: {v}")
    if report.get("changed_files") is not None:
        out("  바뀐 파일: " + (", ".join(report["changed_files"]) or "(없음)"))
    t = report.get("tests")
    if t is not None:
        out(f"  테스트: {'통과' if t['exit_code'] == 0 else '실패(종료 코드 ' + str(t['exit_code']) + ')'}")


def run_chat(session: Session, *, ask: Callable[[str], str] = input, out: Callable[[str], None] = print) -> None:
    """대화 루프. ask/out을 바꿔 끼우면 테스트나 다른 화면(웹)에서도 같은 흐름을 쓸 수 있다."""
    out(HELP)
    while True:
        try:
            stage = session.stage
            if stage == "planning":
                if not _planning(session, ask, out):
                    return
            elif stage == "spec":
                if not _spec(session, ask, out):
                    return
            elif stage == "work_plan":
                if not _work_plan(session, ask, out):
                    return
            elif stage == "revise":
                if not _revise(session, ask, out):
                    return
            else:
                out("시작할 문서가 없습니다. --doc으로 기획서를 주세요.")
                return
        except ExtractionError as e:
            out(f"⚠ {e}")
            if ask("계속할까요? [Y/n] ").strip().lower() in ("n", "no", "아니", "ㄴ"):
                return


def _common(cmd: str, session: Session, out, ask=None) -> bool | None:
    """공통 명령. 처리했으면 True, 종료면 False, 해당 없으면 None."""
    if cmd == "/종료":
        out("저장했습니다. 같은 --session으로 다시 실행하면 이어서 합니다.")
        return False
    if cmd == "/상태":
        out(str(session.status()))
        return True
    if cmd.startswith("/기획수정"):
        text = cmd[len("/기획수정"):].strip()
        if text:
            edit_plan(session, text, ask or input, out)
        else:
            out("  사용법: /기획수정 <바꿀 내용을 문장으로>")
        return True
    if cmd == "/명세갱신":
        out("  기술 명세를 다시 만듭니다…")
        spec, problems, how = session.refresh_spec()
        out(f"  {how} 갱신 완료. API {len(spec['apis'])}개, 사람이 답할 질문 {len(session.open_questions())}개")
        for m in problems:
            out(f"  ⚠ 명세 검증: {m}")
        return True
    if cmd == "/계획갱신":
        if session.state["spec"] is None:
            out("  기술 명세가 아직 없습니다.")
            return True
        out("  작업 계획을 다시 만듭니다…")
        _, problems, how = session.refresh_work_plan()
        out(f"  {how} 갱신 완료")
        for m in problems:
            out(f"  ⚠ {m}")
        return True
    if cmd == "/코드반영":
        out("  바뀐 기획을 코드에 반영합니다…")
        result, report = session.sync_code()
        out("  " + result["summary"])
        show_report(report, out)
        return True
    return None


def _planning(session: Session, ask, out) -> bool:
    qs = session.questions()
    if not qs:
        out("기획서에 비어 있는 항목이 없습니다. 기술 명세 단계로 넘어갑니다.")
        session.state["stage"] = "spec"
        session.save()
        return True
    items = session.planning_prompts()
    out(f"\n[기획서] 아직 비어 있는 내용이 {len(qs)}개 있어요. 아래 질문에 편하게 답해 주세요. (번호를 붙여도, 한꺼번에 문장으로 말해도 됩니다)")
    out("          모르는 건 '미정', 나중에 할 거면 /다음 을 입력하세요.")
    for i, q in enumerate(items, 1):
        out(f"  {i}. {q['question']}")
    text = ask("> ").strip()
    handled = _common(text, session, out, ask)
    if handled is not None:
        return handled
    if text == "/다음":
        session.state["stage"] = "spec"
        session.save()
        return True
    if text == "/질문" or not text:
        return True
    edit_plan(session, text, ask, out)
    return True


def _spec(session: Session, ask, out) -> bool:
    if session.state["spec"] is None:
        out("\n[기술 명세] 만드는 중… (업무 영역 규칙 도구 사용)")
        spec, problems = session.make_spec()
        out(f"  API {len(spec['apis'])}개, 데이터 {len(spec['data_entities'])}개, 사람이 답할 질문 {len(spec['open_questions'])}개")
        for m in problems:
            out(f"  ⚠ 명세 검증: {m}")
    pending = session.open_questions()
    if not pending:
        if session.state["stale"]["spec"] or session.state["full_stale"]["spec"]:
            out("답한 내용을 기술 명세에 반영합니다… (바뀐 기능만 다시 만듭니다)")
            _, problems, how = session.refresh_spec()
            out(f"  {how} 갱신 완료")
            for m in problems:
                out(f"  ⚠ 명세 검증: {m}")
            return True      # 새로 생긴 질문이 있을 수 있어 다시 확인한다
        out("답할 질문이 더 없습니다. 작업 계획 단계로 넘어갑니다.")
        session.make_work_plan()
        return True
    q = pending[0]
    out(f"\n[질문 {len(session.state['answered']) + 1}] ({q['feature_id']}/{q['axis']}) {q['question']}")
    if q.get("proposal"):
        out(f"  제안: {q['proposal']}   (그대로 쓰려면 Enter 또는 '제안대로')")
    text = ask("> ").strip()
    handled = _common(text, session, out, ask)
    if handled is not None:
        return handled
    if text == "/건너뛰기":
        session.skip_open_question(q["index"])
    elif text == "/다음":
        for p in pending:
            session.skip_open_question(p["index"])
    elif text == "/질문":
        pass
    else:
        out("  결정: " + session.answer_open_question(q["index"], text))
    return True


def _work_plan(session: Session, ask, out) -> bool:
    wp = session.state["work_plan"]
    out("\n[작업 계획] 코드를 쓸 수 있는 파일 범위")
    for t in wp["tasks"]:
        out(f"  {t['id']} {t['title']} (기능 {', '.join(t['feature_ids'])})")
        for f in t["files"]:
            out(f"      [{f['action']}] {f['path']} — {f['purpose']}")
    text = ask("이대로 코드를 쓸까요? (y = 진행 / 고치고 싶은 내용을 문장으로 입력) > ").strip()
    handled = _common(text, session, out, ask)
    if handled is not None:
        return handled
    if text.lower() in ("y", "yes", "네", "예", "ㅇㅇ"):
        out("\n[코드 작성] 진행 중…")
        result, report = session.write()
        out("  " + result["summary"])
        for u in result.get("unresolved") or []:
            out(f"  ? 미해결: {u}")
        show_report(report, out)
        out("이제 코드를 수정하고 싶으면 문장으로 요청하세요. (예: '문의하기 버튼을 누르면 서버에러가 나는 걸 고쳐줘')")
    elif text:
        _, problems = session.make_work_plan(feedback=text)
        for m in problems:
            out(f"  ⚠ {m}")
    return True


def _revise(session: Session, ask, out) -> bool:
    stale = session.stale_summary()
    if stale.get("code"):
        out(f"\n※ 기획이 바뀐 뒤 코드에 반영하지 않은 기능: {stale['code'] if stale['code'] == '전체' else ' '.join(stale['code'])} (/코드반영)")
    text = ask("\n수정 요청 > ").strip()
    handled = _common(text, session, out, ask)
    if handled is not None:
        return handled
    if not text:
        return True
    out("  수정 중…")
    result, report = session.revise(text)
    out("  " + result["summary"])
    for u in result.get("unresolved") or []:
        out(f"  ? 확인 필요: {u}")
    show_report(report, out)
    return True


def main() -> int:
    p = argparse.ArgumentParser(description="대화로 기획서 보완 → 기술 명세 → 코드 작성 → 코드 수정")
    p.add_argument("--session", default="output/chat", help="대화 상태와 코드를 저장할 폴더 (이미 있으면 이어서 진행)")
    p.add_argument("--doc", help="기획서 파일 (.pdf .docx .md .txt) — 새 대화를 시작할 때만")
    p.add_argument("--ui-doc", help="UI 기획서/화면 계획 파일")
    p.add_argument("--design-dir", help="피그마 페이지별 txt 폴더")
    p.add_argument("--stack", help="기술 스택 (생략하면 기획서의 '사용 기술' 표)")
    p.add_argument("--test-cmd", help='테스트 명령 (예: "python -m pytest -q"). 주의: 모델이 쓴 코드가 이 컴퓨터에서 실행됩니다')
    p.add_argument("--model", help="모델 이름")
    args = p.parse_args()

    session = Session(args.session, model=args.model)
    try:
        if session.stage == "new":
            if not args.doc:
                print("새 대화를 시작하려면 --doc이 필요합니다.", file=sys.stderr)
                return 1
            print(f"문서 읽는 중: {args.doc}")
            session.start(args.doc, ui_doc=args.ui_doc, design_dir=args.design_dir, stack=args.stack,
                          test_command=shlex.split(args.test_cmd) if args.test_cmd else None)
        else:
            print(f"이전 대화를 이어서 합니다 (단계: {session.stage})")
        run_chat(session)
    except (ExtractionError, FileNotFoundError, ValueError) as e:
        print(f"오류: {e}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\n저장했습니다. 같은 --session으로 다시 실행하면 이어서 합니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
