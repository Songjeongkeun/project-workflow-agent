"""A05 배포 확인: 띄운 서비스의 첫 화면과 /version 커밋을 본다 (예전 배포 후 검사 대신)."""

import httpx
import pytest

import config
from agents import a05_deployer

SHA = "a58015d0f4e1c2b3a4d5e6f708192a3b4c5d6e7f"


class FakeServer:
    """주소별로 돌려줄 응답을 차례대로 꺼낸다. 마지막 응답은 계속 돌려준다."""

    def __init__(self, routes: dict[str, list]):
        self.routes = routes
        self.calls = []

    def get(self, url, **kw):
        self.calls.append(url)
        path = url.split(":9012", 1)[1]
        answers = self.routes[path]
        status, body = answers.pop(0) if len(answers) > 1 else answers[0]
        if status is None:
            raise httpx.ConnectError("refused")
        return httpx.Response(status, text=body, request=httpx.Request("GET", url))


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(a05_deployer, "CHECK_INTERVAL", 0)
    monkeypatch.setattr(config, "DEPLOY_CHECK_SECONDS", 1)

    def make(routes):
        fake = FakeServer(routes)
        monkeypatch.setattr(a05_deployer.httpx, "get", fake.get)
        return fake

    return make


def results(checks):
    return [(c["name"], c["result"]) for c in checks]


def test_passes_when_home_answers_and_version_matches(server):
    server({"/": [(200, "<html>")], "/version": [(200, f'{{"sha": "{SHA}"}}')]})
    checks = a05_deployer.check_deployment("http://host:9012", SHA)
    assert results(checks) == [("home", "pass"), ("version", "pass")]
    assert checks[1]["detail"] == f"커밋 {SHA[:7]} 확인"


def test_old_project_without_version_checks_home_only(server):
    server({"/": [(200, "<html>")], "/version": [(404, "Not Found")]})
    assert results(a05_deployer.check_deployment("http://host:9012/", SHA)) == [("home", "pass"), ("version", "skipped")]
    # 화면 앱이 없는 주소에 첫 화면 HTML을 돌려줘도 /version이 없는 것으로 본다
    server({"/": [(200, "<html>")], "/version": [(200, "<!doctype html><html>")]})
    assert results(a05_deployer.check_deployment("http://host:9012", SHA)) == [("home", "pass"), ("version", "skipped")]


def test_waits_until_the_new_container_answers(server):
    """띄운 직후에는 연결이 안 되거나 예전 커밋이 응답하다가, 새 컨테이너가 뜨면 통과한다."""
    fake = server({
        "/": [(None, ""), (200, "<html>")],
        "/version": [(None, ""), (200, "0000000 old"), (200, SHA)],
    })
    assert results(a05_deployer.check_deployment("http://host:9012", SHA)) == [("home", "pass"), ("version", "pass")]
    assert len(fake.calls) == 6


def test_deploy_stops_when_service_never_answers(server, monkeypatch):
    """끝까지 응답이 없으면 배포를 마치지 않고 멈춘다 (배포 담당이 다시 시도한다)."""
    server({"/": [(None, "")], "/version": [(None, "")]})
    url = "http://host:9012"
    monkeypatch.setattr(a05_deployer, "_tool", lambda run_id, name, sha: {"deployment_id": "d1", "deployment_url": url})
    with pytest.raises(Exception, match="배포했지만 확인하지 못했습니다: 첫 화면 연결 안 됨"):
        a05_deployer.deploy({"run_id": 1, "redeploy": True}, SHA)


def test_deploy_reports_the_check(server, monkeypatch):
    server({"/": [(200, "<html>")], "/version": [(200, SHA)]})
    monkeypatch.setattr(a05_deployer, "_tool", lambda run_id, name, sha: {"deployment_id": "d1", "deployment_url": "http://host:9012"})
    out = a05_deployer.deploy({"run_id": 1, "redeploy": True}, SHA)
    assert out["check"] == f"첫 화면 응답 200, 커밋 {SHA[:7]} 확인"
    assert out["summary"].endswith(out["check"])
