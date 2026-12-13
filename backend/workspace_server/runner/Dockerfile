# 생성된 코드의 설치·빌드·테스트 명령을 실행하는 이미지 (workspace_server/sandbox.py)
# 서버에서 한 번 빌드: docker build -t orbit-runner:2 backend/workspace_server/runner
FROM node:22-bookworm-slim

# Debian은 시스템 Python에 pip 설치를 막는다(PEP 668). 설치 위치가 작업 공간 안(PYTHONUSERBASE)이라 풀어 둔다
ENV PIP_BREAK_SYSTEM_PACKAGES=1 \
    PIP_NO_CACHE_DIR=1 \
    npm_config_cache=/tmp/.npm \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PIP_CONSTRAINT=/etc/orbit-pip-constraints.txt

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-pip make git ca-certificates libatomic1 \
 && rm -rf /var/lib/apt/lists/*

# A04 화면 테스트용 Playwright와 Chromium. 테스트는 네트워크 없이 돌아 실행 중에 브라우저를 받을 수 없으므로 미리 넣는다.
# 프로젝트의 requirements.txt가 다른 버전을 받으면 브라우저와 맞지 않으니 버전을 고정한다 (PIP_CONSTRAINT)
RUN echo "playwright==1.66.0" > /etc/orbit-pip-constraints.txt \
 && pip3 install playwright==1.66.0 \
 && python3 -m playwright install --with-deps chromium \
 && chmod -R a+rX /ms-playwright \
 && rm -rf /var/lib/apt/lists/*
