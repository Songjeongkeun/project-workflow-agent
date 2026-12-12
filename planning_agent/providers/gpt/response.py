# Responses API의 최종 JSON과 추론 데이터를 구분해 응답을 읽는다.
from collections.abc import Mapping
from core.model_runtime import ModelError
from providers.common.json_response import parse_json_response
from storage.initial_resume import WireReply


# SDK 객체와 사전 형태 응답의 필드 값을 같은 방식으로 읽는다.
def get(value, name, default=None):
    return value.get(name, default) if isinstance(value, Mapping) else getattr(value, name, default)


# 응답에서 음이 아닌 정수 사용량만 읽는다.
def _count(obj, name):
    n = get(obj, name)
    return n if type(n) is int and n >= 0 else None


# 공급자가 보고한 토큰 수를 항목별로 정리한다.
def usage_counts(response):
    usage = get(response, 'usage')
    inp, out, total = (_count(usage, name) for name in ('input_tokens','output_tokens','total_tokens'))
    reasoning = _count(get(usage, 'output_tokens_details'), 'reasoning_tokens')
    cached = _count(get(usage, 'input_tokens_details'), 'cached_tokens')
    # 공급자 출력 합계에는 추론 토큰이, 입력 합계에는 캐시 읽기 토큰이 이미 포함되어 있다.
    return dict(input_tokens=inp, output_tokens=out, reasoning_tokens=reasoning,
                cache_read_input_tokens=cached, cache_creation_input_tokens=None,
                total_tokens=total, tool_use_prompt_tokens=None,
                total_minus_known_components=(total-inp-out if None not in (total,inp,out) else None))


# 공급자 원본 응답에서 재개와 검증에 필요한 값을 가져온다.
def wire_reply(response, key):
    status = get(response, 'status')
    reason = get(get(response, 'incomplete_details'), 'reason')
    finish = ('STOP' if status == 'completed' else
              'MAX_TOKENS' if status == 'incomplete' and reason == 'max_output_tokens' else
              'SAFETY' if status == 'incomplete' and reason == 'content_filter' else 'INCOMPLETE')
    blocked = finish == 'SAFETY'
    messages = []
    unexpected = False
    output = get(response, 'output')
    if not isinstance(output, (list, tuple)):
        output = []
        unexpected = True
    for item in output:
        typ = get(item, 'type')
        if typ == 'reasoning':
            continue
        if typ != 'message' or get(item, 'role') != 'assistant':
            unexpected = True
            continue
        if get(item, 'status') != 'completed':
            unexpected = True
        content = get(item, 'content')
        if not isinstance(content, (list, tuple)):
            unexpected = True
            content = []
        parts = []
        for part in content:
            kind = get(part, 'type')
            if kind == 'refusal':
                blocked = True
            elif kind == 'output_text' and isinstance(get(part, 'text'), str):
                parts.append(get(part, 'text'))
            else:
                unexpected = True
        messages.append(''.join(parts).strip())
    if finish == 'STOP' and unexpected:
        finish = 'UNEXPECTED_OUTPUT'
    model = get(response, 'model')
    return WireReply(request_digest=key, finish=finish, blocked=blocked,
        candidate_count=len(messages), text=messages[0] if finish == 'STOP' and len(messages)==1 and not blocked else '',
        usage=usage_counts(response), model_version=model if isinstance(model, str) else None)


# 공급자 응답을 지정된 공통 응답 모델로 해석한다.
def parse_reply(reply, schema, *, max_tokens, output_limit, trace=None):
    if reply.blocked:
        raise ModelError('OpenAI 응답이 거부되거나 차단됐어.', kind='refusal')
    if reply.finish == 'MAX_TOKENS':
        raise ModelError('OpenAI 출력/추론 토큰 상한에 도달했어. 불완전 응답은 저장하지 않아.',
                         kind='response_length' if max_tokens < output_limit else 'response_length_limit')
    if reply.finish != 'STOP' or reply.candidate_count != 1 or not reply.text:
        raise ModelError('OpenAI가 유일한 최종 JSON 응답을 정상 완료하지 않았어.', kind='response_schema')
    return parse_json_response(reply.text, schema, provider='gpt', label='OpenAI', trace=trace)


# 입증할 수 있는 전송 참조 오류만 정리한다. 공통 검증에서 각 필드, 기존 오류, 읽기 위치, 실제 변경을 확인한다.
# 실제 근거로 확인한 정확성 검토 오류의 번호만 보정한다.
def normalize_accuracy_issue_indices(response, payload, *, trace=None):
    from extraction.structured_contracts import AccuracyVerdict
    if not isinstance(response, AccuracyVerdict) or response.field_audit is None:
        return response
    fields = payload.get('current_draft')
    if not isinstance(fields, list) or not fields or any(
            not isinstance(f, dict) or type(f.get('review_index')) is not int
            or f['review_index'] != n or not isinstance(f.get('path'), str)
            or 'local_key' not in f or (f['local_key'] is not None and not isinstance(f['local_key'], str))
            for n, f in enumerate(fields)):
        return response
    keys = [(f['path'], f['local_key']) for f in fields]
    if len(set(keys)) != len(keys):
        return response
    audit = response.field_audit
    statuses = [*audit.supported, *(p.field_index for p in audit.problems),
                *(u.field_index for u in audit.uncertain)]
    if len(statuses) != len(keys) or set(statuses) != set(range(len(keys))):
        return response
    if any(not p.issue_indices or len(set(p.issue_indices)) != len(p.issue_indices)
           or any(not 0 <= i < len(response.issues) for i in p.issue_indices) for p in audit.problems):
        return response
    # 정확한 단일 필드 오류만 대상으로 삼고 누락 지적이나 번호 순서를 추측하지 않는다.
    def exact_key(issue):
        if len(issue.targets) != 1:
            return None
        t = issue.targets[0]
        return (t.path, t.local_key)
    by_key = {keys[p.field_index]: p for p in audit.problems}
    referenced = {i for p in audit.problems for i in p.issue_indices}
    edits = []
    for pos, receipt in enumerate(audit.problems):
        if len(receipt.issue_indices) != 1:
            continue
        key = keys[receipt.field_index]
        old = receipt.issue_indices[0]
        wrong_key = exact_key(response.issues[old])
        if wrong_key is None or wrong_key == key or wrong_key not in by_key:
            continue
        # 중복된 참조는 실제 해당 필드에도 별도로 존재한다.
        if old not in by_key[wrong_key].issue_indices:
            continue
        # 다른 복수 대상 지적이 해당 필드에 걸칠 수 있다. 대상이 불명확하면 단일 참조로 보정하지 않는다.
        candidates = [i for i, issue in enumerate(response.issues)
                      if any(t.local_key == key[1] and (t.path == key[0]
                             or t.path == key[0].rpartition('.')[0]) for t in issue.targets)]
        if len(candidates) != 1:
            continue
        new = candidates[0]
        if exact_key(response.issues[new]) != key or new in referenced:
            continue
        edits.append((pos, receipt.field_index, old, new))
    if not edits:
        return response
    result = response.model_copy(deep=True)
    for pos, _, _, new in edits:
        result.field_audit.problems[pos].issue_indices = [new]
    if trace:
        trace('gpt_accuracy_issue_indices_normalized', {'references': [
            {'field_index': field, 'before': old, 'after': new} for _, field, old, new in edits]})
    return result


# 새 지적 없이 이전 미해결만 남은 경우를 정규화하고 최종 판정은 기존 병합 절차에서 계산한다.
def normalize_pending_recheck_validity(response, payload, *, trace=None):
    from extraction.structured_contracts import RecheckVerdict
    if (not isinstance(response, RecheckVerdict) or response.valid or response.issues
            or not any(c.status == 'unresolved' for c in response.issue_checks)):
        return response
    prior, changes = payload.get('previous_issues'), payload.get('previous_changes')
    if (not isinstance(prior, list) or not prior or not isinstance(changes, list)
            or not changes or any(not isinstance(i, dict) or not isinstance(i.get('issue_id'), str)
                                  or not i['issue_id'] for i in prior)
            or any(not isinstance(c, dict) or not isinstance(c.get('path'), str)
                   or 'local_key' not in c or (c['local_key'] is not None and not isinstance(c['local_key'], str))
                   for c in changes)):
        return response
    ids = [i['issue_id'] for i in prior]
    seen = [c.issue_id for c in response.issue_checks]
    keys = [(c['path'], c['local_key']) for c in changes]
    checked = [(c.path, c.local_key) for c in response.change_checks]
    if (len(ids) != len(set(ids)) or len(seen) != len(ids) or set(seen) != set(ids)
            or len(keys) != len(set(keys)) or len(checked) != len(keys) or set(checked) != set(keys)
            or any(not c.reason.strip() for c in response.issue_checks)
            or any(c.status != 'supported' or not c.reason.strip() or not c.source_indices
                   for c in response.change_checks)):
        return response
    result = response.model_copy(update={'valid': True}, deep=True)
    if trace:
        trace('gpt_recheck_pending_validity_normalized', {'unresolved_issue_ids': [
            c.issue_id for c in result.issue_checks if c.status == 'unresolved']})
    return result
