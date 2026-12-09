# 실패한 실제 요구사항을 미처리 요청으로 등록하고 재처리 결과를 원래 요청과 연결한다.

from hashlib import sha256
from core.planning_schema import PendingInput


# 처리하지 못한 실제 요구사항을 안정적인 요청 ID와 함께 등록한다.
def record_failed_input(state, text, reason):
    text = text.strip()
    if not text or '\x00' in text:
        return
    digest = sha256(text.encode('utf-8')).hexdigest()
    if any(row.digest == digest and row.status == 'pending' for row in state.input_requests):
        return
    state.input_requests.append(PendingInput(id=f'I{len(state.input_requests)+1:04d}',
        text=text,digest=digest,reason=reason))


# 재처리에 성공한 원문 요청만 찾아 해결 상태로 바꾼다.
def resolve_retried_input(state, text):
    text = text.strip()
    digest = sha256(text.encode('utf-8')).hexdigest()
    for request in state.input_requests:
        if request.status == 'pending' and request.digest == digest and request.text == text:
            request.status, request.resolved_by = 'resolved', text
