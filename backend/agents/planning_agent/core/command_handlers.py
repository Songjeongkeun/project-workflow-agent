# 저장된 프로젝트를 대상으로 CLI 명령을 실행하고 원문·질문·문서 상태를 조회한다.

# Python 코드로만 처리 가능한 조회/관리 명령 실제로 실행(LLM 호출 X)

import json
import re
from hashlib import sha256
from core.planning_logic import question_text
from questions.required_check import rank_questions, prune_advisory_questions
from proposals.proposal_flow import handoff_status, proposal_text
from storage.atomic_io import json_text

# 저장된 TXT 원문 목록 및 개별 원문 위치 조회(/sources: 원문 ID와 파일명 반환, /source-DOC: 원문 ID와 파일명 저장 경로 반환)
# 저장된 TXT 문서의 ID·목록·원문 경로를 개발자용 명령으로 조회한다.
def source_command(self, message):
    rows = (self._read_bytes(self.input_path) or b'').splitlines()
    documents = [row for line in rows if (row := json.loads(line)).get('kind') == 'document']
    if message == '/sources':
        return '\n'.join(f'[{row["document_id"]}] {row["name"]}' for row in documents) or '저장된 TXT 원문이 없습니다.'
    document_id = message.removeprefix('/source').strip().upper()
    if not re.fullmatch(r'DOC-[0-9]{6,}', document_id):
        raise ValueError('사용법은 /source DOC-000001입니다. /sources에서 실제 원문 ID를 확인해주세요.')
    row = next((item for item in documents if item['document_id'] == document_id), None)
    if row is None:
        raise ValueError('이 프로젝트에서 해당 TXT 원문 ID를 찾을 수 없습니다.')
    path = self._source_path(row['sha256'])
    raw = self._read_bytes(path)
    if raw is None or sha256(raw).hexdigest() != row['sha256']:
        raise ValueError('저장된 TXT 원문을 읽을 수 없거나 내용이 손상됐습니다.')
    return f'[{document_id}] {row["name"]}\n원문 파일 · {path}'

# 보관된 원문의 해시를 검증하고 내부 저장 경로 없이 원문 내용과 목록을 표시한다.
def source_view(project, command):
    from storage.file_reader import decode_text
    history=[json.loads(line) for line in (project._read_bytes(project.input_path) or b'').splitlines() if line.strip()]
    if command=='/sources':
        if not history:return '저장된 원문 입력이 없어요.'
        
        return '\n'.join(f"{i}. {row['name'] if row.get('kind')=='document' else row.get('text','')}" for i,row in enumerate(history,1))
    document_id=command.split(' ',1)[1].upper()
    row=next((r for r in history if r.get('kind')=='document' and r.get('document_id')==document_id),None)
    if not row:raise ValueError('원문을 찾을 수 없어요.')
    raw=project._read_bytes(project._source_path(row['sha256']))
    if raw is None or sha256(raw).hexdigest()!=row['sha256']:raise ValueError('원문이 손상됐어요.')
    return row['name']+'\n'+decode_text(raw)


# 프로젝트 조회/질문 관리/문서 생성 및 승인 등 CLI 명령 실행(모든 기능을 구현하는 것이 아니라 필요한 함수를 호출해서 실행)
# CLI 명령 수행
def execute_command(self, message: str) -> str:
    with self.lock:
        state = self.read()
        if message in ('/sources', '/source') or message.startswith('/source '):
            return source_command(self, message)
        if message in ('/generate-document', '/approve-document', '/document-status'):
            from document.document_flow import document_status
            if message == '/document-status':
                return json_text(document_status(self.output_path)).rstrip()
            if not self.output_path.is_file() or not state.cells:
                return '저장된 요구사항이 없습니다. 요구사항을 입력해주세요.'
            from planning_graph import invoke_document_graph
            action = 'approve' if message == '/approve-document' else 'generate'
            result = invoke_document_graph(self.processor, state, self.output_path, action=action)
            if action == 'approve':
                return f"기획서를 승인했습니다.\nPDF · {result['pdf']}\nWord · {result['docx']}"
            return f"기획서 초안을 생성했습니다.\nPDF · {result['pdf']}\nWord · {result['docx']}"
        if message == '/state':
            return json_text(state.model_dump(mode='json')).rstrip()
        if message == '/handoff':
            return json_text(handoff_status(self.template, state)).rstrip()
        if message == '/questions':
            prune_advisory_questions(state)
            rank_questions(state)
            return (f'[{state.questions[0].id}] {question_text(state,state.questions[0])}' if state.questions else '대기 중인 질문이 없어.')
        if message == '/suggestions':
            return proposal_text(state)
        if message == '/pending-inputs':
            return '\n'.join(f'[{r.id}] {r.reason}\n{r.text}' for r in state.input_requests if r.status == 'pending') or '미해결 입력이 없어.'
        withdrawal = re.fullmatch(r'\s*/withdraw-input\s+(I\d{4,})\s*',message,re.I)
        if withdrawal:
            row = next((r for r in state.input_requests
                        if r.id == withdrawal.group(1).upper() and r.status == 'pending'),None)
            if row is None:
                return '철회할 미처리 입력 ID가 없습니다. /pending-inputs로 확인해 주세요.'
            if not self.state_path.exists():
                raise ValueError('저장된 프로젝트 기록이 없습니다.')
            row.status='withdrawn'
            row.resolved_by=message.strip()
            self._commit(state)
            return f'{row.id} 요청을 철회했습니다. 확정 요구사항과 변경 이력은 유지했습니다.'
        if message == '/question-history':
            latest = {}
            for record in state.required_answer_history:
                latest[record.token] = record
            labels = {'answered':'답변 완료', 'partial':'일부 답변', 'deferred':'보류', 'cancelled':'취소', 'reopened':'다시 열림', 'superseded':'변경되어 재검토 필요'}
            lines = [f"[{record.question.id}] {token} · {('제안 단계로 전환' if record.status=='deferred' and not record.raw_answer and token.split(':',1)[0] in ('done','technology') else labels[record.status])} · {question_text(state, record.question)}"
                     for token, record in latest.items()]
            lines.extend(f'[{token}] 보류 (이전 버전 기록)' for token in state.deferred_required if token not in latest)
            lines.extend(f'[{token}] 답변 완료 (이전 버전 기록)' for token in state.resolved_required if token not in latest)
            lines.extend(f'[{q.id}] 보류 · {question_text(state,q)}' for q in state.deferred_questions)
            return '\n'.join(lines) or '저장된 필수 질문 답변 이력이 없어.'
        if not self.state_path.exists():
            raise ValueError('저장된 프로젝트 기록이 없습니다.')
        if message == '/brief':
            from core.rule_catalog import pack_requirements
            document = self.template.export(state)
            # 기존 /brief의 내보내기 결과를 유지하되 이미 최신이면 상태를 다시 저장하지 않는다.
            if (self._read_bytes(self.output_path) == json_text(document).encode('utf-8')
                    and self._read_bytes(self.rules_path) == json_text(pack_requirements(document)).encode('utf-8')):
                return f'요구사항 JSON을 저장했습니다. {self.output_path}'
        self._commit(state)
        return f'요구사항 JSON을 저장했습니다. {self.output_path}'


