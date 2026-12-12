# Planning Agent

요구사항 TXT와 자연어 대화를 바탕으로 검증된 **요구사항 JSON과 Word·PDF 기획서**를 만드는 LangGraph 기반 에이전트다. 정보가 부족하면 확인 질문이나 보완 제안을 제시하고, 사용자가 결정한 내용을 반영해 기획서를 갱신한다.

- 현재 버전: A01-REFACTOR-01-18.67
- 운영 모델: GPT-6 Luna
- 에이전트 프레임워크: LangGraph
- 실행 환경: Python 3.12

## 빠른 시작

Python 3.12를 사용한다. PDF 생성에는 LibreOffice가 필요하다.

저장소 최상위에서 `planning_agent` 폴더로 이동한다.

```powershell
cd planning_agent
```

가상환경을 생성하고 활성화한다.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

필요한 패키지를 설치한다.

```powershell
python -m pip install -r requirements.txt
```

`main.py`가 있는 폴더의 `.env`에 OpenAI API 키를 설정한다.

```dotenv
OPENAI_API_KEY=발급받은_API_키
```

[장비 예약 예제](examples/01-equipment-reservation.txt)로 프로젝트를 시작한다. 운영 모델은 **GPT-6 Luna**다.

```text
python main.py --data-dir "." --project DEMO01 --chat --gpt-max-http-attempts 36 --file "examples/01-equipment-reservation.txt"
```

진단 로그를 함께 저장하려면 다음과 같이 실행한다.

```text
python main.py --data-dir "." --project DEMO01 --chat --gpt-max-http-attempts 36 --diagnostics --file "examples/01-equipment-reservation.txt"
```

새 프로젝트의 최초 요구사항은 [최초 입력 TXT 양식](templates/planning_initial_input.txt)으로 작성한다.

파일은 실행할 때 `--file`로 지정하거나 채팅을 연 뒤 `/load 파일경로`로 등록한다.

기존 프로젝트를 이어서 작업하려면 같은 프로젝트 ID와 데이터 디렉터리를 지정하고 `--file`을 생략한다.

```text
python main.py --data-dir "." --project DEMO01 --chat --diagnostics
```

## 에이전트 작업 흐름

1. **원문 등록과 요구사항 추출**

   최초 TXT의 형식을 검사하고 원문을 프로젝트에 보관한다. 기능과 완료 기준, 권한·예외, 화면, 데이터, 기술 스택, 출시 계획을 구조화한다.

2. **검증과 보완**

   추출한 값을 원문 근거와 대조하고 필수 항목과 항목 간 참조를 검사한다.

   구조적 오류, 의미적 불일치, 누락된 요구사항 및 잘못된 참조를 검토한다. 교정이 필요한 경우 허용된 변경 범위 안에서 자동 교정과 재검증을 수행한다.

   확인이 필요한 값은 질문으로 묻는다. 필수 기술 선택이 비어 있으면 후보를 제시하며, 사용자가 답변하거나 제안을 승인하기 전까지 필요한 경우 문서 생성을 보류한다.

3. **대화로 조회·편집**

   자연어로 기존 요구사항을 조회하거나 추가·수정·삭제할 수 있다.

   항목명·기능 ID·섹션 등 조회 대상이 저장된 JSON에서 명확히 식별되면 모델 호출 없이 해당 값을 보여준다.

   변경 요청은 요청 범위, 기존 요구사항 보존 여부, 항목 간 참조 및 변경 결과를 검증한 뒤 반영한다.

4. **기획서 생성·검토**

   필수 조건이 충족되면 확정 요구사항 JSON으로 Word·PDF 초안을 만든다.

   `/document-status`로 최신 문서 상태를 확인하고, 두 산출물을 검토한 뒤 `/approve-document`로 승인한다.

   승인 시 요구사항 JSON과 Word·PDF의 해시를 대조한다. 승인 이후 요구사항이 변경되면 기존 문서의 최신성과 승인 상태를 다시 확인한다.

5. **재개와 인계**

   `/retry-initial`로 중단된 최초 분석을 재시도할 수 있고, 처리되지 않은 후속 입력은 `/pending-inputs`에서 확인한다.

   `/handoff`는 필수 요구사항과 원문 검증을 기준으로 후속 작업에 인계할 수 있는지 안내한다.

### 자연어 입력 예시

| 입력 | 처리 |
| --- | --- |
| `장비 예약 신청 보여줘` | 기능명으로 저장된 요구사항 조회 |
| `FEAT-001 완료 기준 보여줘` | 기능 ID에 해당하는 완료 기준 조회 |
| `1차 출시 일정 알려줘` | 출시 단계 이름으로 해당 일정 조회 |
| `1차 출시 일정을 개발 시작 후 6주 이내로 바꿔줘` | 변경 대상과 범위를 검증한 뒤, 조건 충족 시 최신 초안 갱신 |
| `부족한 필수 요구사항을 제안해 줘` | 필수 요구사항 보완 제안 요청 |
| `현재 기획서 상태 알려줘` | 문서 생성 및 승인 상태 조회 |

### 채팅 명령

| 채팅 명령 | 용도 |
| --- | --- |
| `/load 파일경로`, `/sources` | 최초 TXT 등록 및 저장 원문 목록 조회 |
| `/state`, `/questions` | 요구사항 및 확인 질문 조회 |
| `/propose`, `/suggestions` | 보완 제안 요청 및 조회 |
| `/approve P0001 T1`, `/reject P0001 T1` | 화면에 표시된 제안 ID를 사용해 승인하거나 반려 |
| `/generate-document`, `/document-status`, `/approve-document` | 기획서 생성·상태 확인·승인 |
| `/retry-initial`, `/pending-inputs`, `/retry-input I0001` | 중단된 최초 분석 또는 처리되지 않은 후속 요청 재시도 |
| `/handoff`, `/exit` | 인계 가능 여부 확인 및 채팅 종료 |

### 로컬 저장 경로

경로는 `--data-dir`을 기준으로 한다.

| 디렉터리 | 내용 |
| --- | --- |
| `projects/` | 프로젝트 상태, 최초 TXT, 입력 이력, 분석 재개 기록 |
| `outputs/` | 프로젝트 ID별 요구사항·규칙 JSON, Word·PDF, 문서 검토·승인 기록, 변경 이력 |
| `diagnostics/` | `--diagnostics`를 사용했을 때 저장하는 실행 진단 로그 |

## 코드 구조

| 경로 | 역할 |
| --- | --- |
| `main.py` | Planning Agent 운영 CLI 진입점 |
| `planning_agent.py` | 에이전트 공통 처리 및 프로젝트 실행 인터페이스 |
| `planning_graph.py` | LangGraph 기반 작업 흐름 및 실행 경로 관리 |
| `core/` | 요구사항 스키마, 자연어 요청 분류, 실행 계획, 조회 및 공통 처리 |
| `extraction/` | 최초 요구사항 추출, 구조 검증, 의미 검증, 자동 교정 및 재검증 |
| `updates/` | 요구사항 추가·수정·삭제, 변경 범위 검증 및 기존 요구사항 보존 |
| `questions/` | 필수 확인 질문 생성 및 사용자 답변 처리 |
| `proposals/` | AI 보완 제안 생성·조회·승인·반려 |
| `providers/` | GPT 모델 호출, 응답 처리, 오류 복구 및 사용량 관리 |
| `storage/` | 원문, 프로젝트 상태, 근거, 입력 파싱 및 분석 재개 관리 |
| `document/` | Word·PDF 기획서 생성 및 문서 승인 관리 |
| `templates/` | 최초 요구사항 입력 양식 |
| `examples/` | 요구사항 입력 예제 |
| `tests/` | 단위 테스트, 통합 테스트 및 회귀 테스트 |
| `tests/fixtures/` | 테스트 재현 및 회귀 검증용 데이터 |
| `requirements.txt` | 운영 환경 의존성 |
| `requirements-gpt.txt` | GPT 관련 의존성 |

## 요구사항 검증 및 안정성

요구사항 추출과 변경 과정에서는 다음 항목을 검증한다.

- 최초 요구사항 입력 형식 및 필수 입력 항목
- 요구사항 JSON의 구조, 자료형 및 ID 유효성
- 원문과 추출된 요구사항의 의미적 일치 여부
- 원문에 명시된 기능, 정책, 완료 기준 및 예외 처리의 누락 여부
- 기능과 화면, 데이터, 정책 및 예외 처리 간 참조 관계
- 자동 교정의 허용 범위 및 교정 결과
- 사용자 변경 요청과 실제 변경 범위의 일치 여부
- 변경 대상이 아닌 기존 요구사항 및 원문 근거의 보존 여부
- 요구사항 추가·수정·삭제 이후의 참조 유효성
- 프로젝트 상태 저장, 복원 및 실패한 입력의 재처리
- 사용자 승인에 따른 AI 제안 반영
- 요구사항과 생성된 기획서의 최신성 및 승인 상태

검증을 통과하지 못한 변경 후보는 확정 요구사항에 임의로 반영하지 않는다.

자동 교정 이후에는 교정 결과를 재검증하며, 필요한 정보가 부족하거나 사용자 결정이 필요한 경우에는 확인 질문 또는 보완 제안을 사용한다.

## 운영 모델 선정 및 비교 실험

아래 결과는 GPT 전용 운영 구조로 전환하기 전에 수행한 모델 비교 실험 기록이다.

현재 운영 코드에서는 GPT 공급자를 유지하며, Claude 및 Gemini 관련 실행 코드와 비교 실험 CLI는 제거하였다.

동일한 장비 예약 TXT와 공통 워크플로로 **모델별 1회** 실행했다. 다섯 모델 모두 검토 대상 출시 기능 5개에서 F1 1.000을 기록했고, 요구사항 저장과 Word·PDF 생성 및 승인을 완료했다.

| 모델 | 총 토큰 | API 호출 | 최초 분석 | 최초 실행 전체 | 예상 API 비용 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Claude Sonnet 5.5 | 499,982 | 13회 | 4분 14초 | 4분 35초 | $1.3998 |
| Gemini 3.5 Flash-Lite | 147,325 | 8회 | **40초** | **44초** | $0.0850 |
| Gemini 3.8 Flash | 188,846 | 8회 | 5분 25초 | 7분 03초 | $0.3339 |
| **GPT-6 Luna** | **146,555** | **8회** | 1분 44초 | 1분 59초 | **$0.0203** |
| GPT-6 Sol | 266,671 | 12회 | 3분 02초 | 3분 13초 | $0.7663 |

최초 분석은 구조화 시작부터 내부 검증 통과까지, 최초 실행 전체는 기술 제안 검증과 결과 저장까지다.

사용자 승인 대기와 문서 생성 시간은 집계에서 제외했다. 비용은 실행 당시 요금과 GPT 캐시 할인을 적용한 추정치다.

공급자별 프롬프트·토큰 집계 방식에 차이가 있으며, 전체 요구사항 F1과 반복 실행 편차는 측정하지 않았다.

[총 토큰](images/01_total_tokens.png) · [실행 시간](images/02_elapsed_time.png) · [API 호출](images/03_api_calls.png) · [예상 비용](images/04_estimated_api_cost.png)

### 운영 모델 선정 결과

**GPT-6 Luna**

Gemini 3.5 Flash-Lite가 가장 빨랐고 두 모델 모두 핵심 기능과 완료 기준을 보존했다.

Luna는 원문에 명시된 ‘예약 시간 분 단위 관리’를 확정 동작 정책으로 분류했고, 예상 비용은 Gemini 3.5 Flash-Lite보다 약 76% 낮았다.

정책을 후속 에이전트가 활용하기 쉬운 형태로 전달하는 점과 실행 비용을 고려해 Luna를 운영 모델로 선택했다.

## 검증 결과

### 이전 버전 실제 API 검증

#### 실제 운영 흐름 (`LUNA_PROD07`)

최초 TXT 분석부터 요구사항 조회·수정·삭제, AI 제안 검토, 최종 문서 승인까지 확인했다.

- HTTP 시도: 26회
- 총 사용량: 316,419토큰
- 최종 요구사항 및 기획서 승인 완료
- 최종 승인 기록과 Word·PDF 파일 해시 일치

#### 실제 실행 점검 (`LUNA_LOST_PROPERTY_COMMENT01`)

최초 TXT에서 기능 3개와 완료 기준 6개를 대조했다.

React 제안 승인 후 Word·PDF를 생성하고 최종 승인 기록의 해시를 확인했다.

- 최초 분석 및 제안 생성: HTTP 8회
- 자연어 제안 승인: HTTP 2회
- 총 사용량: 129,137토큰
- 기능 조회: HTTP 호출 없음
- 문서 상태 확인: HTTP 호출 없음
- 최종 문서 승인: HTTP 호출 없음
- 최종 승인 기록 및 문서 해시 확인 완료

### 최신 로컬 회귀 검증

2026년 12월 12일 기준 Stage 8·9 리팩터링 및 Docstring 정리 이후 다음 검증을 수행했다.

| 검증 항목 | 결과 |
| --- | --- |
| Python 컴파일 검사 | PASS |
| LangGraph Runtime Smoke Test | PASS |
| 핵심 기능 회귀 테스트 | 342 passed |
| 전체 회귀 테스트 | 3,104 passed |
| 하위 테스트 | 307 subtests passed |
| 테스트 실패 | 0건 |
| Pydantic 직렬화 경고 | 1건 |
| Git 공백 오류 수정 후 재검증 | 49 passed |
| Git Diff Check | PASS |

전체 회귀 테스트 실행 시간은 419.39초였다.

전체 테스트 이후 발견된 Git 공백 오류 5건을 수정했으며, 관련 테스트 49건과 컴파일 검사 및 Git 공백 검사를 다시 수행해 통과했다.

LangGraph Runtime Smoke Test는 실제 그래프를 실행하는 방식으로 검증했으며, 외부 LLM API는 호출하지 않았다.

최신 로컬 회귀 검증 결과는 기존 실제 API 검증 결과와 구분한다. Stage 8·9 수정 이후 실제 LLM API 기반의 최종 재검증은 아직 수행하지 않았다.

### 검증 실행 방법

`main.py`가 있는 폴더에서 실행한다.

테스트 패키지를 설치한다.

```text
python -m pip install pytest
```

LangGraph 실행 여부를 확인한다.

```text
python main.py --check-graph
```

Python 컴파일 검사를 실행한다.

```text
python -m compileall -q main.py planning_agent.py planning_graph.py core document extraction providers proposals questions storage updates tests
```

전체 회귀 테스트를 실행한다.

```text
python -m pytest tests -q
```

핵심 기능 회귀 테스트만 실행하려면 다음 명령을 사용한다.

```text
python -m pytest tests/test_stage3_structure_refactor.py tests/test_stage6_crud_integration.py tests/test_stage7_minimal_followup.py tests/test_parser_initial_integration.py tests/test_initial_resume.py tests/test_unified_correction.py tests/test_unified_validation.py tests/test_unified_evidence_contract.py tests/test_unified_regression_restore.py tests/test_initial_parser.py -q
```

## 보안 및 로컬 데이터 관리

실제 API 키가 담긴 `.env`와 사용자 입력·결과·로그가 담긴 `projects/`, `outputs/`, `diagnostics/`는 로컬에 보관한다.

다음 파일과 디렉터리는 Git 저장소에 포함하지 않는다.

- 실제 API 키 및 환경변수 파일
- 사용자 요구사항 원문 및 프로젝트 상태 데이터
- 생성된 요구사항 JSON 및 Word·PDF 기획서
- API 실행 진단 로그
- Python 가상환경 및 실행 캐시
- 로컬 설치 패키지 및 임시 작업 파일
- 개인 개발 환경 설정 및 백업 파일

테스트 코드와 테스트 fixtures는 회귀 검증의 재현성을 위해 유지하되, 실제 API 키, 개인정보 및 외부 공개가 제한된 데이터가 포함되지 않도록 관리한다.