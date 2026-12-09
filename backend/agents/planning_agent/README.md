# Planning Agent

요구사항 TXT와 자연어 대화를 바탕으로 검증된 **요구사항 JSON과 Word·PDF 기획서**를 만드는 LangGraph 기반 에이전트다. 정보가 부족하면 확인 질문이나 보완 제안을 제시하고, 사용자가 결정한 내용을 반영해 기획서를 갱신한다.

- **추출·검증** — 기능, 완료 기준, 예외, 화면, 데이터와 정책을 구조화하고 원문 근거와 항목 간 참조를 확인한다.
- **대화 편집** — 요구사항을 조회·추가·수정·삭제하고, AI 제안을 승인하거나 반려한다. 저장된 프로젝트를 다시 열어 이어서 작업할 수 있다.
- **문서 생성·인계** — 요구사항 JSON과 Word·PDF를 생성하고, 문서 승인 및 후속 에이전트 인계 상태를 관리한다.

## 빠른 시작

Python 3.12를 사용한다. PDF 생성에는 LibreOffice가 필요하다. `main.py`가 있는 폴더에서 다음 명령을 실행한다.

```text
python -m pip install -r requirements.txt
```

`.env`에 OpenAI API 키를 설정한다.

```dotenv
OPENAI_API_KEY=발급받은_API_키
```

[장비 예약 예제](examples/01-equipment-reservation.txt)로 프로젝트를 시작한다. 운영 모델은 **GPT-6 Luna**다.

```text
python main.py --data-dir "." --project DEMO01 --chat --gpt-max-http-attempts 36 --file "examples/01-equipment-reservation.txt"
```

새 요구사항은 [최초 입력 TXT 양식](templates/planning_initial_input.txt)으로 작성하거나 `--file` 없이 실행해 채팅창에 입력할 수 있다. 기존 프로젝트를 이어서 작업하려면 같은 프로젝트 ID를 지정하고 `--file`을 생략한다.

| 채팅 명령 | 용도 |
| --- | --- |
| `/state`, `/questions` | 요구사항 및 확인 질문 조회 |
| `/propose`, `/suggestions`, `/approve P0001 T1` | 제안 요청·조회·승인. 승인에는 화면에 표시된 ID를 사용 |
| `/generate-document`, `/document-status`, `/approve-document` | 기획서 생성·상태 확인·승인 |
| `/retry-initial`, `/pending-inputs`, `/retry-input I0001` | 중단된 최초 분석 또는 처리되지 않은 후속 요청 재시도 |
| `/handoff`, `/exit` | 인계 가능 여부 확인 및 채팅 종료 |

산출물은 `outputs/`에 저장된다. 프로젝트 ID가 붙은 요구사항·규칙 JSON, Word·PDF 기획서, 문서 검토·승인 기록을 확인할 수 있다.

## 코드 구조

| 경로 | 역할 |
| --- | --- |
| `main.py`, `experiment.py` | Luna 운영 CLI, Claude·Gemini·GPT 비교 실험 CLI |
| `planning_graph.py`, `planning_agent.py` | LangGraph 작업 흐름과 공통 처리 |
| `core/`, `providers/` | 스키마, 요청 계획, 공급자별 모델 호출 |
| `extraction/`, `updates/`, `questions/`, `proposals/` | 추출·검증, 변경, 확인 질문, 제안 관리 |
| `storage/`, `document/` | 원문·프로젝트 상태 저장, 문서 생성·승인 |

## 모델 비교 실험

동일한 장비 예약 TXT와 공통 워크플로로 **모델별 1회** 실행했다. 다섯 모델 모두 검토 대상 출시 기능 5개에서 F1 1.000을 기록했고, 요구사항 저장과 Word·PDF 생성 및 승인을 완료했다.

| 모델 | 총 토큰 | API 호출 | 최초 분석 | 최초 실행 전체 | 예상 API 비용 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Claude Sonnet 5.5 | 499,982 | 13회 | 4분 14초 | 4분 35초 | $1.3998 |
| Gemini 3.5 Flash-Lite | 147,325 | 8회 | **40초** | **44초** | $0.0850 |
| Gemini 3.8 Flash | 188,846 | 8회 | 5분 25초 | 7분 03초 | $0.3339 |
| **GPT-6 Luna** | **146,555** | **8회** | 1분 44초 | 1분 59초 | **$0.0203** |
| GPT-6 Sol | 266,671 | 12회 | 3분 02초 | 3분 13초 | $0.7663 |

최초 분석은 구조화 시작부터 내부 검증 통과까지, 최초 실행 전체는 기술 제안 검증과 결과 저장까지다. 사용자 승인 대기와 문서 생성 시간은 집계에서 제외했다. 비용은 실행 당시 요금과 GPT 캐시 할인을 적용한 추정치다. 공급자별 프롬프트·토큰 집계 방식에 차이가 있으며, 전체 요구사항 F1과 반복 실행 편차는 측정하지 않았다.

[총 토큰](images/01_total_tokens.png) · [실행 시간](images/02_elapsed_time.png) · [API 호출](images/03_api_calls.png) · [예상 비용](images/04_estimated_api_cost.png)

**선정 결과 — GPT-6 Luna.** Gemini 3.5 Flash-Lite가 가장 빨랐고 두 모델 모두 핵심 기능과 완료 기준을 보존했다. Luna는 원문에 명시된 ‘예약 시간 분 단위 관리’를 확정 동작 정책으로 분류했고, 예상 비용은 Gemini 3.5 Flash-Lite보다 약 76% 낮았다. 정책을 후속 에이전트가 활용하기 쉬운 형태로 전달하는 점과 실행 비용을 고려해 Luna를 운영 모델로 선택했다.

## 검증 결과

- **실제 운영 흐름 (`LUNA_PROD07`)** — 최초 TXT 분석부터 요구사항 조회·수정·삭제, AI 제안 검토, 최종 문서 승인까지 확인했다. 후속 대화를 포함해 HTTP 시도 26회와 총 316,419토큰을 기록했고, 최종 승인 기록과 Word·PDF 파일 해시가 일치했다.
- **로컬 회귀 검증** — 운영·실험 진입점의 LangGraph 스모크 테스트를 통과했다. 철회한 GPT 옵션용 테스트 파일 `tests/test_gpt_combined_append_review.py`를 제외한 기준으로 테스트 2,594건과 세부 테스트 380건을 통과했다.

`main.py`가 있는 폴더에서 로컬 검증을 실행한다.

```text
python -m pip install pytest
python main.py --check-graph
python experiment.py --check-graph
python -m pytest -q
```

실제 API 키가 담긴 `.env`와 사용자 입력·결과·로그가 담긴 `projects/`, `outputs/`, `diagnostics/`는 로컬에 보관한다.
