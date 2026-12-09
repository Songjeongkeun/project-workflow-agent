# GPT 요청 데이터와 전송 형식의 복원 지침을 함께 준비한다.

from core.review_transport import expand_shared_values
from providers.common.transport import serialize_payload
from providers.gpt.contract_guidance import guide_request


LEDGER_FORMAT = 'gpt_accuracy_ledger_v1'
LEDGER_COLUMNS = ('fact_id', 'source_ref', 'description', 'disposition', 'targets', 'issue_ids')
LEDGER_INSTRUCTION = (
    'gpt_accuracy_ledger_v1: payload가 기존 검토 입력이다. coverage_ledger의 columns 순서대로 '
    'rows의 각 배열을 하나의 행으로 읽는다. 각 값·원문 번호·대상·오류 ID는 그대로이며 기존 판정 기준이 적용된다. '
    '응답은 기존 스키마와 실제 값·ID를 사용하고 표 형식을 쓰지 않는다.'
)


# 정확성 검토의 압축 표를 공통 판정 목록으로 복원한다.
def expand_accuracy_ledger(wire):
    body = (expand_shared_values(wire['payload'], wire['shared_values'])
            if wire['shared_values'] else dict(wire['payload']))
    table = body['coverage_ledger']
    body['coverage_ledger'] = [dict(zip(table['columns'], row, strict=True)) for row in table['rows']]
    return body


# 정확성 검토의 반복 키를 줄이고 정확한 복원 여부를 검사한다.
def compact_accuracy_ledger(payload, wire, instruction):
    from core.semantic_transport import FORMAT

    if (payload.get('review_phase') != 'accuracy' or payload.get('recovery_feedback')
            or payload.get('retry_field_indices') or 'transport_format' in payload):
        return wire, instruction
    ledger = payload.get('coverage_ledger')
    if (not isinstance(ledger, list) or not ledger
            or any(not isinstance(row, dict) or row.keys() != set(LEDGER_COLUMNS) for row in ledger)):
        return wire, instruction

    shared = wire is not payload and wire.get('transport_format') == FORMAT
    body = dict(wire['payload'] if shared else payload)
    body['coverage_ledger'] = {
        'columns': list(LEDGER_COLUMNS),
        'rows': [[row[column] for column in LEDGER_COLUMNS] for row in ledger],
    }
    candidate = {'transport_format': LEDGER_FORMAT, 'payload': body,
                 'shared_values': wire['shared_values'] if shared else []}
    guidance = LEDGER_INSTRUCTION + ('\n' + instruction if shared else '')
    previous_bytes = len(serialize_payload(wire).encode('utf-8'))
    if wire is not payload:
        previous_bytes += len(instruction.encode('utf-8'))
    candidate_bytes = len(serialize_payload(candidate).encode('utf-8')) + len(guidance.encode('utf-8'))
    if previous_bytes - candidate_bytes < 1000 or expand_accuracy_ledger(candidate) != payload:
        return wire, instruction
    return candidate, guidance


# GPT 요청을 직렬화하고 선택한 전송 형식에 필요한 지침을 더한다.
def prepare_request_data(payload, task, contract, *, review, trace=None):
    wire_payload, task = guide_request(payload, task, contract, review=review)
    if review:
        from extraction.form_completion import form_completion_review_guidance

        task += form_completion_review_guidance(payload)
    data = serialize_payload(wire_payload)
    if review and contract == 'TurnReview':
        from core.review_transport import compact_review_payload, INSTRUCTION

        wire = compact_review_payload(wire_payload)
        instruction = INSTRUCTION
        event = 'turn_review_transport'
    else:
        from core.semantic_transport import compact_recheck_source, compact_semantic_payload, INSTRUCTION

        wire = compact_semantic_payload(wire_payload, contract, review=review)
        instruction = INSTRUCTION
        event = 'semantic_input_transport'
        if review and contract == 'RecheckVerdict':
            wire, instruction = compact_recheck_source(wire_payload, wire, instruction)
        elif review and contract == 'AccuracyVerdict':
            wire, instruction = compact_accuracy_ledger(wire_payload, wire, instruction)
    if wire is wire_payload:
        return data, task

    compact_data = serialize_payload(wire)
    if trace:
        trace(event, {'format': wire['transport_format'], 'contract': contract,
                      'original_chars': len(data), 'wire_chars': len(compact_data),
                      'instruction_chars': len(instruction),
                      'original_utf8_bytes': len(data.encode('utf-8')),
                      'wire_utf8_bytes': len(compact_data.encode('utf-8')),
                      'instruction_utf8_bytes': len(instruction.encode('utf-8'))})
    return compact_data, task + '\n' + instruction
