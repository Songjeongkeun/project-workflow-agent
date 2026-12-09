"""테스트는 내 PC의 .env와 상관없이 임시 에이전트(stub)를 쓴다.

.env에서 실제 에이전트를 고르면 테스트가 LLM을 부르거나 실제 GitHub에 푸시할 수 있다.
config가 .env를 읽기 전에 환경 변수를 먼저 정해 둔다 (load_dotenv는 이미 있는 값을 덮어쓰지 않는다).
"""

import os

for n in range(1, 7):
    os.environ[f"ORBIT_A0{n}_AGENT"] = "stub"
