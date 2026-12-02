# 파일 구조·Git 관리·주석 정리 안내


## 1. 파일 구조와 역할

| 위치 | 하는 일 | Git 관리 |
| --- | --- | --- |
| `main.py` | CLI 실행, 프로젝트 불러오기·저장, 대화 및 구조화 응답, 진단 연결 | 포함 |
| `planning_agent.py` | 공통 업무 프롬프트와 Claude 추출·검토·변경 처리기 | 포함 |
| `planning_graph.py` | LangGraph 노드·분기·작업 순서·저장·문서 생성 연결 | 포함 |
| `core/` | 스키마, 공통 모델 실행, 요청 계획·조회·명령·기술 정책·응답 | 포함 |
| `extraction/` | 최초 추출, 구조 검증, 원문 반영·정확성·완료 조건 검토와 교정 | 포함 |
| `updates/` | 추가·수정·삭제·답변과 관계·출시 제외 정리 | 포함 |
| `questions/` | 추가 질문의 생성·독립 검토·보류·재개·종료·이력 | 포함 |
| `proposals/` | 필수·선택 제안의 범위·생성·검토·부분 승인·반려 | 포함 |
| `storage/` | TXT 읽기, 원문 근거, 원자적 저장, 미처리 요청 | 포함 |
| `document/` | Word·PDF 생성과 파일 해시·사용자 승인 관리 | 포함 |
| `templates/planning-template.json` | Agent가 사용하는 요구사항 필드와 자료형 양식 | 포함·실행에 필요 |
| `templates/planning_form.pdf` | 기획서 양식의 참고 원본 | 포함 권장·실행 코드가 직접 읽는 입력은 아님 |
| `tests/` 및 `tests/fixtures/` | 회귀 테스트와 기록된 모델 응답 재현 자료 | 포함 권장 |
| `examples/` | 예제 TXT 입력 | 포함 권장 |
| `requirements.txt` | 실행 의존성 목록과 LibreOffice 설치 안내 | 포함 |
| `.env.example` | 비밀값 없는 환경변수 예시 | 포함 |
| `.gitignore` | 실행 데이터·캐시·비밀값 제외 규칙 | 포함 |
| `projects/` | 실제 프로젝트 상태·원문·이력·잠금·저장 복구 기록 | 제외·별도 보관 |
| `outputs/` | 실제 요구사항 JSON·규칙 JSON·Word·PDF·승인·출력 이력 | 제외·필요 결과 별도 보관 |
| `diagnostics/` | 실제 모델 호출·사용량·원문 처리·실패 로그 | 제외·원인 분석 시 별도 보관 |


`core/action_routing.py`의 Python 분류 코드는 명확한 CLI와 호환 경로를 담당한다. 표준 LLM 자연어 작업 계획은 `core/request_planning.py`에서 구성하고 `planning_graph.py`가 실행한다. 파일 이름만 보고 자연어 전체가 정규식으로 처리된다고 보면 안 된다.

### 운영 Python 파일별 역할

#### 루트 실행 파일

| 파일 | 하는 일 |
| --- | --- |
| `main.py` | 실행 인자를 받아 프로젝트를 불러오고, 자연어·파일·CLI 입력과 저장·진단 출력을 연결한다. |
| `planning_agent.py` | Claude에 전달할 공통 프롬프트와 모델 호출 인터페이스, 요구사항 처리기를 정의한다. |
| `planning_graph.py` | 요청 분류부터 추출·검증·질문·제안·저장·문서 승인까지 LangGraph 실행 순서를 관리한다. |

#### core/

| 파일 | 하는 일 |
| --- | --- |
| `core/__init__.py` | core 하위 모듈을 패키지로 묶는다. |
| `core/action_routing.py` | 사용자 입력을 조회·제안·관리 명령으로 분류한다. 실제 작업 실행은 다른 처리기에 맡긴다. |
| `core/claude_runtime.py` | Claude 설정과 API 호출, 응답 스키마·출력 예산·공급자 오류 및 진단 기록을 관리한다. |
| `core/command_handlers.py` | 저장된 프로젝트를 대상으로 CLI 명령을 실행하고 원문·질문·문서 상태를 조회한다. |
| `core/model_runtime.py` | 모델 응답을 검증하고 작업 전체가 공유하는 복구 예산 안에서 실패 단계를 재시도한다. |
| `core/natural_commands.py` | 명확한 자연어 관리 요청을 CLI 명령으로 변환하고 제안 선택 대상을 확인한다. |
| `core/object_contract.py` | 추출·수정 응답의 자료형을 정의하고 템플릿에 맞는 모델 입출력 계약으로 변환한다. |
| `core/planning_logic.py` | 요구사항 값·행·근거를 조회하고, 검증된 변경과 기능 연결을 프로젝트 상태에 반영한다. |
| `core/planning_schema.py` | 프로젝트 상태·질문·제안·검토 결과의 자료형과 ID·참조·상태 전이 검증을 정의한다. |
| `core/read_queries.py` | 조회 대상을 분류하고 저장된 기능·정책·데이터·기술 정보를 읽기 전용 응답으로 구성한다. |
| `core/request_planning.py` | 자연어 요청을 순서와 의존성이 있는 작업으로 해석하고 독립 검토를 거쳐 실행 계획을 만든다. |
| `core/requirement_semantics.py` | 추출·수정·의미 검토에서 공유하는 완료 조건과 분류·근거 보존 지침을 정의한다. |
| `core/response_normalization.py` | 중복 응답과 형식 차이를 정리하되 충돌하거나 다른 의미를 가진 모델 응답은 보존한다. |
| `core/rule_catalog.py` | 동일한 규칙 문장을 참조 형태로 저장하고 기존 JSON 및 문서 표시 형태로 복원한다. |
| `core/technology_policy.py` | 확정 요구사항과 기술 선택·결정 유보를 바탕으로 필요한 기술 영역과 누락을 계산한다. |
| `core/user_response.py` | 프로젝트의 실제 처리 결과·질문·제안·차단 사유·산출물을 사용자용 응답으로 구성한다. |

#### extraction/

| 파일 | 하는 일 |
| --- | --- |
| `extraction/__init__.py` | extraction 하위 모듈을 패키지로 묶는다. |
| `extraction/completion_coverage.py` | 원문에 명시된 기능 조건이 완료 기준에 반영됐는지 독립적으로 검토하고 근거를 확인한다. |
| `extraction/field_audit.py` | 실제 필드·화면·관계 및 플랫폼 정보의 검토 대상을 만들고 검토 결과의 유효성을 확인한다. |
| `extraction/initial_strategy.py` | 긴 최초 입력을 영역별로 추출하고 정확한 원문 번호와 기능 목록을 다음 단계에 전달한다. |
| `extraction/response_normalization.py` | 추출·수정·검토 응답의 중복과 표기 차이를 기존 내부 계약에 맞게 정리한다. |
| `extraction/semantic_coordinator.py` | 독립 의미 검토와 허용 범위 교정을 조율하고 정상 후보를 보호하면서 결과를 재검증한다. |
| `extraction/semantic_correction.py` | 검토 근거로 교정 가능 범위를 계산하고 인용·변경 권한·기존 값 보존을 검사한다. |
| `extraction/semantic_references.py` | 실제 원문·필드·행에 읽기 참조를 부여하고 모델이 제출한 참조를 기존 대상으로 연결한다. |
| `extraction/semantic_reviewer.py` | 원문 누락·왜곡·분류·관계와 완료 조건을 독립 검토하고 교정 후 재검증을 수행한다. |
| `extraction/semantic_validator.py` | 의미 검토의 실제 대상·인용·판정 근거와 교정 권한을 검증해 입증되지 않은 변경을 차단한다. |
| `extraction/structured_candidate.py` | 구조화 추출 후보를 정규화하고 원문 인용·필드·기능 참조 및 구조 교정을 검증한다. |
| `extraction/structured_contracts.py` | 구조화 추출·의미 검토·교정 결과에 사용하는 자료형과 오류 식별자를 정의한다. |
| `extraction/structured_initial.py` | 최초 입력의 추출·구조 교정·독립 의미 검토를 수행하고 검증된 결과 또는 미완료 초안을 보존한다. |

#### updates/

| 파일 | 하는 일 |
| --- | --- |
| `updates/__init__.py` | updates 하위 모듈을 패키지로 묶는다. |
| `updates/answer_flow.py` | 추가 입력·질문 답변·수정·삭제 요청을 모델 계획과 독립 검토를 거쳐 기존 상태에 반영한다. |
| `updates/release_dependencies.py` | 기능 삭제·출시 제외에 따른 전용 참조를 정리하고 오래된 출시 요약을 검사한다. |
| `updates/scope_consistency.py` | 출시 목록 생략과 명시적 제외를 구분해 근거 없는 출시 범위 변경 질문을 차단한다. |
| `updates/turn_repair.py` | 검토에서 지적된 변경안만 교정하고 기존 작업의 순서·대상과 정상 내용을 보존한다. |

#### questions/

| 파일 | 하는 일 |
| --- | --- |
| `questions/__init__.py` | questions 하위 모듈을 패키지로 묶는다. |
| `questions/decision_flow.py` | 질문 답변의 대상과 원문 근거를 연결하고 기존 질문 콜백의 검증을 지원한다. |
| `questions/question_consistency.py` | 이번 변경으로 함께 해소되는 관련 질문의 근거를 검토하고 상태에 반영한다. |
| `questions/question_display.py` | 보류 중인 질문의 실제 내용과 재개 안내를 사용자에게 표시한다. |
| `questions/question_policy.py` | 검토된 질문 중요도를 반영하고 필수 정보와 검토 상태를 기준으로 질문 종료 여부를 판단한다. |
| `questions/question_scope.py` | 이전 질문 검토를 재사용할 수 있는지 확인하고 이번 변경과 관련된 질문 문맥을 구성한다. |
| `questions/required_check.py` | 필수 정보와 질문의 현재값·답변·보류·종료 이력을 관리하고 추가 확인 대상을 계산한다. |
| `questions/simple_questions.py` | 추가 질문 후보를 만들고 독립 검토로 질문의 필요성·중요도·대상·부분 답변을 확인한다. |

#### proposals/

| 파일 | 하는 일 |
| --- | --- |
| `proposals/__init__.py` | proposals 하위 모듈을 패키지로 묶는다. |
| `proposals/proposal_flow.py` | 필수·선택 제안의 생성·검토·부분 승인·반려와 원문 검증·수렴 상태를 관리한다. |
| `proposals/proposal_policy.py` | 자동 필수 제안과 요청 기반 선택 제안의 범위를 구분하고 기존 확정값과 충돌을 검사한다. |

#### storage/

| 파일 | 하는 일 |
| --- | --- |
| `storage/__init__.py` | storage 하위 모듈을 패키지로 묶는다. |
| `storage/atomic_io.py` | 임시 파일을 이용한 원자적 저장과 UTF-8 JSON 출력을 제공한다. |
| `storage/evidence_store.py` | 원문 인용에 안정적인 근거 ID를 부여하고 변경·검토에 사용된 근거의 실제 위치를 확인한다. |
| `storage/file_reader.py` | TXT 인코딩과 입력 크기를 검사하고 긴 원문을 겹치는 구간으로 나눈다. |
| `storage/request_state.py` | 실패한 실제 요구사항을 미처리 요청으로 등록하고 재처리 결과를 원래 요청과 연결한다. |

#### document/

| 파일 | 하는 일 |
| --- | --- |
| `document/__init__.py` | document 하위 모듈을 패키지로 묶는다. |
| `document/document_flow.py` | 요구사항 JSON에서 Word·PDF를 생성하고 파일 해시로 문서의 최신 여부와 승인을 관리한다. |
| `document/planning_word.py` | 요구사항 JSON을 기획서 양식의 Word로 작성하고 LibreOffice를 이용해 PDF로 변환한다. |

### 테스트 파일별 확인 범위

테스트는 실행 서비스에 필수는 아니지만 Git에는 남기는 것을 권장한다. 이후 수정이 기존 동작을 깨뜨리는지 비교할 근거이기 때문이다. `tests/fixtures/`는 런타임 데이터가 아니라 회귀 테스트의 재현 자료다. 파일명에 이전 프로젝트 ID가 있어도 그 이유만으로 삭제하면 관련 테스트가 실패할 수 있다.

| 파일 | 확인 범위 |
| --- | --- |
| `tests/__init__.py` | 테스트 패키지 구성 |
| `tests/test_claude_recovery_stability.py` | Claude 호출 복구와 공유 예산·응답 검증의 안정성 |
| `tests/test_claude_runtime.py` | Claude 설정·응답 스키마·API 오류 분류와 진단 마스킹 |
| `tests/test_document_integration.py` | 문서 생성·최신 해시·승인 및 변경 후 승인 무효화 |
| `tests/test_feature_name_reference.py` | 기능 이름·ID 및 기존 참조의 연결 |
| `tests/test_graph_workflow_regression.py` | 실제 그래프의 분기·질문·제안·문서 실행 흐름 |
| `tests/test_initial_quote_restoration.py` | 최초 추출에서 인용문 복원과 실제 원문 일치 |
| `tests/test_question_tier_regression.py` | 필수·선택 질문의 등급과 보류·해결 상태 |
| `tests/test_refactor_runtime_and_review.py` | 공통 실행기와 독립 검토의 연결 |
| `tests/test_required01_reference_replay.py` | 기록된 최초 요구사항 응답의 참조 복원 |
| `tests/test_required8_regression.py` | 필수 입력과 요구사항 수렴 조건 |
| `tests/test_semantic_feature_link_merge.py` | 의미 교정에서 기능 관계 병합과 정상 연결 보존 |
| `tests/test_semantic_missing_merge.py` | 누락된 요구사항 보완과 기존값 보존 |
| `tests/test_semantic_new_row_scope.py` | 신규 행 교정의 허용 범위와 근거 |
| `tests/test_semantic_null_normalization.py` | 의미 검토의 빈 값·삭제 표현 정규화 |
| `tests/test_semantic_partial_validation.py` | 의미 교정의 부분 검증과 정상 후보 보존 |
| `tests/test_semantic_repair_scope.py` | 의미 교정 범위 제한과 범위 밖 변경 차단 |
| `tests/test_semantic_scope_filter.py` | 허용된 의미 교정 필터와 잘못된 대상 차단 |
| `tests/test_semantic_shared_budget.py` | 독립 검토와 교정 단계의 공유 복구 예산 |
| `tests/test_stage1_semantic_stability.py` | 초기 의미 검토의 정상 판정과 오류 보존 |
| `tests/test_stage2_initial_extraction.py` | 최초 구조화 추출과 필드·원문 근거 검증 |
| `tests/test_stage2_slot_extraction.py` | 단일 필드 기반 최초 추출의 구조 계약 |
| `tests/test_stage3_row_references.py` | 행별 읽기 참조와 실제 값 연결 |
| `tests/test_stage3_semantic_review.py` | 누락·정확성·교정 후 독립 의미 검토 |
| `tests/test_stage3_stability.py` | 구조화 검토와 부분 복구의 안정성 |
| `tests/test_stage3_structure_refactor.py` | 추출·검토 모듈 분리와 기존 참조 호환성 |
| `tests/test_structural_repair_regression.py` | 구조 오류 교정과 정상 값·원문 인용 보존 |
| `tests/test_v1852_regression.py` | 기존 요구사항 처리 흐름 |
| `tests/test_v1853_diagnostics.py` | 모델 호출·오류·사용량 진단 |
| `tests/test_v1854_grammar_fallback.py` | 명령 문법 판정과 호환 분류 경로 |
| `tests/test_v1855_proposal_policy.py` | 자동 필수 제안과 요청 기반 선택 제안 정책 |
| `tests/test_v1856_semantic_reference_regression.py` | 의미 검토의 실제 읽기·쓰기 참조 |
| `tests/test_v1857_partial_lifecycle.py` | 부분 처리 이후 제안·질문 상태의 생명주기 |
| `tests/test_v1858_selected_approval_recovery.py` | 선택한 제안 승인 범위의 독립 복구 |
| `tests/test_v1859_compound_recovery.py` | 복합 요청의 순서·실패·복구 |
| `tests/test_v1860_source_adjudication.py` | 원문 근거에 따른 기존 오류의 유지·취소 판정 |
| `tests/test_v1861_review_scope.py` | 변경과 무관한 정상 검토 범위 보존 |
| `tests/test_v1862_regression.py` | 기능 삭제와 전용 참조 정리·공통 데이터 보존 |
| `tests/test_v1863_graph.py` | 그래프 상태와 실행 분기 |
| `tests/test_v1863_regression.py` | 기능별 완료 조건과 사용자 변경 반영 |
| `tests/test_v1864_regression.py` | 의미 검토 재현과 원문 세부 조건 보존 |
| `tests/test_v1865_regression.py` | 이전 정상 의미 검토와 교정 범위 보존 |
| `tests/test_v1866_graph.py` | 조회와 저장 그래프 분리 |
| `tests/test_v1866_regression.py` | 복합 조회의 대상별 범위 |
| `tests/test_v1867_regression.py` | 기능·데이터 변경 범위와 기존값 보존 |
| `tests/test_v1868_completion_receipts.py` | 완료 조건별 실제 반영 위치의 검토 증명 |
| `tests/test_v1869_query_scope.py` | 특정 기능과 프로젝트 전체 조회 범위 구분 |
| `tests/test_v1870_compound_boundaries.py` | 자연어 복합 요청의 작업 경계 |
| `tests/test_v1871_question_visibility.py` | 보류·활성 질문의 사용자 표시 |
| `tests/test_v1872_recovery_and_output.py` | 실패 복구와 사용자 결과 안내 |
| `tests/test_v1873_clarification_chat.py` | 충돌 확인 질문의 대화 응답 |
| `tests/test_v1874_answer_ack.py` | 기존 정책 유지 답변의 확인과 질문 해소 안내 |
| `tests/test_v1875_compound_and_deferred_technology.py` | 복합 요청과 기술 구현 결정 유보 |
| `tests/test_v1876_proposal_reconciliation.py` | 요구사항 변경 후 기존 제안의 유효성 정리 |
| `tests/test_v1877_replan_after_partial_repair.py` | 부분 교정 이후 실제 범위에 맞는 재계획 |
| `tests/test_v1878_decisions_and_documents.py` | 사용자 결정·문서 생성·최종 승인 연결 |
| `tests/test_v1878_semantic_requests.py` | 자연어 요청 계획의 독립 의미 검토 |
| `tests/test_v1879_rule_storage.py` | 공통 규칙 참조 저장과 기존 JSON 복원 |
| `tests/test_v1880_completion_coverage.py` | 원문의 명시 조건과 기능별 완료 기준 연결 |
| `tests/test_v1881_completion_scope.py` | 보관 정책과 기능 완료 조건의 범위 구분 |
| `tests/test_v1883_request_and_receipts.py` | 요청 계획 계약과 수정된 행의 부분 보존 근거 |
| `tests/test_v1885_initial_audit_order.py` | 최초 의미 검토 순서와 완료 조건 감사 |
| `tests/test_v1887_relation_evidence.py` | 다중 원문 근거의 관계 증명과 원래 교정 권한 보존 |


## 2. 적용과 확인

1. 실행 중인 채팅은 `/exit`로 종료한다.
2. ZIP을 풀고 기존 프로젝트 루트에 같은 상대 경로로 덮어쓴다. `.env`와 실제 프로젝트·출력·진단 데이터는 ZIP에 없으므로 덮어쓰지 않는다.
3. 아래 명령을 각각 실행한다.

python -m install --upgrade pip
python -m pip install requirements.txt

4. 이후 LibreOffice 다운
https://www.libreoffice.org/download/download-libreoffice/

5. .env 파일 설정 - API_KEY 작성
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=
ANTHROPIC_MODEL=claude-sonnet-5-5
ANTHROPIC_REVIEW_MODEL=claude-sonnet-5-5

6. 테스트
python main.py --check-graph
python -m pytest -q

7. 새 프로젝트 생성
- 자연어로 입력
python main.py --data-dir "." --project DEMO01 --chat
- project DEMO01 부분이 프로젝트 ID가 된다

- TXT 파일 입력
python main.py --data-dir "." --project DEMO02 --file "파일명" --chat


## 3. 산출물

- 프로젝트 생성 후 기획서 생성 시 총 5개의 산출물이 나온다.
1. requirements.json    # 요구사항 구조화 결과
2. rules.json           # 공통 규칙 참조 데이터
3. planning.docx        # Word 기획서
4. planning.pdf         # PDF 기획서
5. planning.review.json # 문서 최신성 및 승인 기록



### 4. 현재 개발 상태

- 핵심 기능 및 독립 실행 인터페이스는 구현된 상태이다.
    - 요구사항 추출 및 구조화
    - 독립 의미 검증 및 자동 교정
    - 질문 및 AI 제안 관리
    - 자연어 기반 요구사항 관리
    - 프로젝트별 상태 저장 및 복구
    - Word 및 PDF 기획서 생성
    - 기획서 승인 및 최신성 검증
    - 회귀 테스트 코드 구성


### 5. 향후 작업


- 프론트/백엔드 통합
- 요구사항 JSON 및 공통 규칙 JSON 연동 계약 확정
- 통합 환경에서의 사용자 접근 권한 관리
- 실제 Claude API 기반 전체 회귀 검증
- 다중 사용자 및 동시 요청 테스트
- API 호출 및 토큰 사용량 최적화
- 코드 리팩터링
- Word 및 PDF 기획서 레이아웃 개선




--------------------------------------------------------

## 최종 검증 결과

검증일: 2026-12-02

| 검증 항목 | 결과 |
|---|---|
| LangGraph Runtime Smoke Test | PASS |
| 전체 회귀 테스트 | 1,276 passed |
| 세부 테스트 | 380 subtests passed |
| 실패 및 오류 | 0건 |
| 테스트 소요 시간 | 94.09초 |

실제 LangGraph 실행 환경과 전체 회귀 테스트를 통해 Planning Agent의 독립 실행 및 기존 기능에 대한 검증을 완료하였다.

현재 Planning Agent의 핵심 기능 구현 및 로컬 회귀 검증을 완료한 상태이며, 상위·후속 에이전트 연동과 웹서비스 통합 검증을 진행할 예정이다.

실제 LLM API 기반 통합 검증, 토큰 사용량 최적화, 코드 리팩터링 및 기획서 디자인 개선은 후속 작업으로 진행한다.





### 최초 프로젝트 입력 시

필수로 잡아놓은 항목들을 전부 최초 프로젝트 입력 시 작성해야 한다.

1. 프로젝트 목적
2. 대상 사용자
3. 핵심 기능
4. 기능별 동작
5. 출시 범위(포함 및 제외 범위)
6. 제공 환경(앱/웹)
7. 기술 스택
8. 기능별 완료 기준