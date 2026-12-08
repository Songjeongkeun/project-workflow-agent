# Project Workflow

프롬프트/기획서 → 기획 JSON → 기술 명세 → 작업 계획 → 코드 생성.

## 폴더 구조
- 루트 `*.py` : 실행 코드 (아래 표 참고)
- `tests/` : API 없이 도는 테스트
- `input/` : 내가 쓰는 입력 파일
- `output/` : 실행 결과 (build.py `--out`, `--workspace`로 지정)
- `.env` : 모델 키 설정 (아래 '모델 설정' 참고)

| 파일 | 역할 |
|---|---|
| build.py | 한 번에 실행: 기획서 → 코드 |
| main.py | 프롬프트/문서 → 기획 JSON (`--update`로 수정) |
| spec_main.py | 기획 JSON → 기술 명세 |
| code_main.py | `plan`(작업 계획) / `write`(코드 작성) |
| a03 | 기획 JSON 하나로 명세→계획→코드 (`./a03 이름`) |
| compare.py | 기대 JSON과 결과 비교 |

## 실행
```
cd code_agent
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python build.py --doc input/planning.pdf --ui-doc input/screen_plan.json --out output/run --workspace output/project
```

## 모델 설정 (.env)
```
ANTHROPIC_API_KEY=...               # 있으면 Claude를 사용 (기본)
ANTHROPIC_MODEL=claude-sonnet-5-5   # 선택. 없으면 이 값이 기본
# OPENAI_API_KEY=...                # OpenAI를 쓰려면
# OPENAI_MODEL=...
# LLM_PROVIDER=openai               # 두 키가 다 있을 때 OpenAI로 강제 (anthropic도 가능)
# ANTHROPIC_MAX_TOKENS=16000        # 한 번의 응답 길이 상한
```
공급자는 LLM_PROVIDER → ANTHROPIC_API_KEY가 있으면 anthropic → 아니면 openai 순서로 정합니다.
`--model`로 실행마다 모델을 바꿀 수 있습니다. `pip install -r requirements.txt`로 anthropic 패키지도 설치하세요.

## 대화형 작업 (chat.py)

기획서의 빈칸, 기술 명세의 "사람이 답할 질문", 코드 수정을 대화로 진행합니다.

```bash
python chat.py --doc 기획서.pdf --ui-doc screen_plan.json --design-dir design_txt --session output/chat
python chat.py --session output/chat      # 이전 대화 이어서 하기
```

흐름: 기획서 빈칸 질문 → 기술 명세의 질문(Enter = 제안대로) → 작업 계획 승인(y 또는 고칠 내용 입력) → 코드 작성 → 수정 요청 반복.
명령: `/상태` `/질문` `/다음` `/건너뛰기` `/명세갱신` `/종료`. 상태는 `output/chat/session.json`에 저장됩니다.
대화로 정한 결정은 이후 단계의 "결정 사항"으로 모델에 전달됩니다. 핵심 로직은 `chat_session.py`(화면과 무관), 터미널 화면은 `chat.py`입니다.

### 대화로 고칠 때는 바뀐 부분만 처리합니다

- **처음 한 번**은 문서 전체를 읽어 기획서 → 명세 → 작업 계획 → 코드를 처음부터 끝까지 만듭니다.
- **그 뒤 대화로 고칠 때**:
  - 기획서(`plan_patch.py`): 모델이 바뀌는 항목만 돌려주고 코드가 그것만 적용합니다. 말하지 않은 항목은 글자 그대로 유지됩니다. 이미 정해 둔 항목을 덮어쓰려 하면 "바꿀까요?"라고 다시 묻습니다.
  - 기술 명세·작업 계획(`partial.py`): 영향받은 기능(FEAT)의 것만 다시 만들어 끼워 넣습니다. 여러 기능에 걸친 항목이 있거나 기술 스택·공통 정책이 바뀌면 안전하게 전체를 다시 만듭니다.
  - 코드: `/코드반영`으로 바뀐 기능과 관련된 파일만 고칩니다.
- 대화 명령: `/기획수정 <말>` (어느 단계에서든), `/명세갱신`, `/계획갱신`, `/코드반영`, `/상태`

입력 자료는 `code_agent/input/`에 직접 준비합니다. `examples/`, `input/`, `output/`, 백업, 가상환경과 실제 API 키가 있는 `.env`는 저장소에 포함하지 않습니다.

## 테스트

`code_agent/`에서 실행합니다. 모델 API 호출 없이 가짜 클라이언트로 검증합니다.

```bash
python -m pytest tests -q
```
