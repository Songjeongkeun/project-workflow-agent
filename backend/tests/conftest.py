"""테스트는 .env와 상관없이 임시 에이전트(stub)를 쓰고, 바깥 서비스에 아무것도 보내지 않는다.

.env에서 실제 에이전트나 연동을 켜 두면(서버처럼) 테스트가 LLM을 부르거나, GitHub에 저장소를 만들고 푸시하거나,
Slack·Notion에 글을 남길 수 있다. config가 .env를 읽기 전에 환경 변수를 먼저 정해 둔다
(load_dotenv는 이미 있는 값을 덮어쓰지 않는다). 연동을 확인하는 테스트는 monkeypatch로 따로 켜고 가짜로 바꾼다.
"""

import os

for n in range(1, 7):
    os.environ[f"ORBIT_A0{n}_AGENT"] = "stub"

# GitHub 저장소 만들기, 브랜치 게시, PR 자동 병합을 끈다
for name in ("ORBIT_CREATE_REPOSITORY", "ORBIT_PUBLISH_BRANCHES", "ORBIT_AUTO_MERGE_PRS"):
    os.environ[name] = "false"

# 바깥 서비스 토큰과 모델 키를 비운다
for name in (
    "GITHUB_TOKEN", "GITHUB_PUSH_TOKEN", "SLACK_BOT_TOKEN", "NOTION_TOKEN", "FIGMA_TOKEN",
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY",
):
    os.environ[name] = ""


def write_planning_pdf(data_dir, pid: int, content: bytes = b"%PDF-1.4 plan") -> None:
    """A01(planning_agent)이 기획서 PDF를 만들 때처럼 요구사항 JSON, PDF, 지문 기록(review.json)을 함께 둔다."""
    import hashlib
    import json

    out = data_dir / "planning_agent" / "outputs"
    out.mkdir(parents=True, exist_ok=True)
    req = b'{"overview": {}}'
    (out / f"p{pid}_requirements.json").write_bytes(req)
    (out / f"p{pid}_planning.pdf").write_bytes(content)
    record = {"status": "pending", "requirements_sha256": hashlib.sha256(req).hexdigest(),
              "pdf_sha256": hashlib.sha256(content).hexdigest()}
    (out / f"p{pid}_planning.review.json").write_text(json.dumps(record), encoding="utf-8")
