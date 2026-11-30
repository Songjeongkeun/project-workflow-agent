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

입력 자료는 `code_agent/input/`에 직접 준비합니다. `examples/`, `input/`, `output/`, 백업, 가상환경과 실제 API 키가 있는 `.env`는 저장소에 포함하지 않습니다.

## 테스트

`code_agent/`에서 실행합니다. 모델 API 호출 없이 가짜 클라이언트로 검증합니다.

```bash
python -m pytest tests -q
```
