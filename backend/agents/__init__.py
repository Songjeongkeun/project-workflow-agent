"""어떤 에이전트를 쓸지 고르는 곳.

팀원이 에이전트를 만들면 해당 줄만 바꾼다. A01은 아래처럼 설정으로 고른다 (맨 아래 참고).

입출력 모양은 agents/schemas.py에 있다.
"""

import config
from agents import stubs

AGENTS = {
    "plan": stubs.plan,                    # A01 기획
    "plan_keep": stubs.keep_confirmed,     # A01 기획 - 확정할 때 에이전트 상태 보관
    "plan_restore": stubs.restore_confirmed,  # A01 기획 - 변경 요청을 취소할 때 확정본 상태로 되돌리기
    "propose_scope": stubs.propose_scope,  # A02 화면 설계 - Figma 작업 범위 제안
    "design": stubs.design,                # A02 화면 설계
    "develop": stubs.develop,              # A03 개발
    "test": stubs.test,                    # A04 테스트
    "answer": stubs.answer,                # A04 검사 결과에 대한 질문에 답하기
    "deploy": stubs.deploy,                # A05 배포
    "qa": stubs.qa,                        # A06 QA
}

# A01을 실제 planning_agent로 (.env: ORBIT_A01_AGENT=planning_agent, OPENAI_API_KEY 사용. 모델은 gpt-6-luna)
# 설정하지 않으면 임시 에이전트를 쓴다. 테스트와 개발 PC가 모르게 OpenAI를 부르지 않게 하려는 것.
if config.A01_AGENT == "planning_agent":
    from agents import a01_planner

    AGENTS["plan"] = a01_planner.plan
    AGENTS["plan_keep"] = a01_planner.keep_confirmed
    AGENTS["plan_restore"] = a01_planner.restore_confirmed

# A02를 실제 design_agent로
if config.A02_AGENT == "design_agent":
    from agents import a02_designer

    AGENTS["propose_scope"] = a02_designer.propose_scope
    AGENTS["design"] = a02_designer.design

# A03를 실제 code_agent로
if config.A03_AGENT == "code_agent":
    from agents import a03_developer

    AGENTS["develop"] = a03_developer.develop

# A04를 실제 test agent로 (배포 전 검사. 배포 뒤 확인은 A05가 한다)
if config.A04_AGENT == "test_agent":
    from agents import a04_tester

    AGENTS["test"] = a04_tester.test
    AGENTS["answer"] = a04_tester.answer

# A05를 실제 배포로
if config.A05_AGENT == "deployer":
    from agents import a05_deployer

    AGENTS["deploy"] = a05_deployer.deploy

# A06을 실제 qa_agent로 (Codex CLI 로그인, Playwright MCP, Docker 필요)
if config.A06_AGENT == "qa_agent":
    from agents import a06_qa

    AGENTS["qa"] = a06_qa.qa
