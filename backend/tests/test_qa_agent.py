"""A06 QA 연결 코드(agents/a06_qa.py)에서 외부 도구 없이 확인할 수 있는 부분."""

import json

from agents import a06_qa


def _result(status, id_, name):
    return {"id": id_, "test_name": name, "input_action": "빈 값으로 저장", "expected_result": "안내가 보인다",
            "actual_result": "저장됐다", "status": status, "note": "재현됨", "evidence": []}


def test_defects_are_fail_results_of_both_phases(tmp_path):
    (tmp_path / "exploratory_result.json").write_text(json.dumps({"results": [
        _result("PASS", "EXP-01-01", "프로그램 접속"), _result("FAIL", "EXP-02-01", "필수 입력 검증"),
        _result("NOT_TESTED", "EXP-03-01", "로그인"),
    ]}), encoding="utf-8")
    (tmp_path / "requirement_result.json").write_text(json.dumps({"results": [_result("FAIL", "REQ-01-03", "중복 예약")]}), encoding="utf-8")
    defects, counts = a06_qa._defects(tmp_path)
    assert [(d["id"], d["phase"]) for d in defects] == [("EXP-02-01", "1차 탐색"), ("REQ-01-03", "2차 요구사항")]
    assert counts == {"1차 탐색": {"PASS": 1, "FAIL": 1, "NOT_TESTED": 1}, "2차 요구사항": {"FAIL": 1}}
    assert "실제 결과: 저장됐다" in defects[0]["body"]


def test_publish_reuses_existing_issue_and_counts_failures(monkeypatch):
    made, existing = [], {}

    def find(repo, marker):
        return existing.get(marker)

    def create(repo, title, body):
        if "실패" in title:
            raise RuntimeError("403")
        url = f"https://github.com/{repo}/issues/{len(made) + 1}"
        made.append(title)
        existing[body.split("<!-- ")[1].split(" -->")[0]] = url
        return url

    monkeypatch.setattr(a06_qa.github, "find_issue", find)
    monkeypatch.setattr(a06_qa.github, "create_issue", create)
    defects = [{"id": "EXP-02-01", "name": "필수 입력", "body": "-"}, {"id": "REQ-9", "name": "실패할 것", "body": "-"}]
    assert a06_qa._publish("team/demo", 3, "a" * 40, defects) == 1
    assert defects[0]["issue_url"] == "https://github.com/team/demo/issues/1" and defects[1]["issue_url"] is None

    again = [{"id": "EXP-02-01", "name": "필수 입력", "body": "-"}]
    assert a06_qa._publish("team/demo", 3, "a" * 40, again) == 0
    assert again[0]["issue_url"] == "https://github.com/team/demo/issues/1" and made == ["[QA] EXP-02-01 필수 입력"]

    nowhere = [{"id": "X", "name": "y", "body": "-"}]
    assert a06_qa._publish(None, 3, "a" * 40, nowhere) == 1 and nowhere[0]["issue_url"] is None


def test_qa_process_gets_no_orbit_secrets(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("HOME", "/home/orbit")
    env = a06_qa._qa_env()
    assert "GITHUB_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env and env["HOME"] == "/home/orbit"
