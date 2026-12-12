# 공급자 공통 JSON 전송 및 응답 예산 계산.
import json

OUTPUT_LIMIT = 65536

# 전송에 필요한 스키마 정보를 유지하며 표현을 축약한다.
def compact_schema(schema):
    # 전송할 중첩 데이터의 값을 순회한다.
    def visit(node):
        if isinstance(node, dict):
            result = {}
            for k, v in node.items():
                if k == 'title' and isinstance(v, str):
                    continue
                if k in ('properties', '$defs', 'definitions', 'patternProperties') and isinstance(v, dict):
                    # 실제 필드명이 title인 경우도 보존한다.
                    result[k] = {name: visit(child) for name, child in v.items()}
                elif k in ('default', 'examples', 'enum', 'const'):
                    result[k] = v
                else:
                    result[k] = visit(v)
            return result
        if isinstance(node, list):
            return [visit(x) for x in node]
        return node
    return visit(schema)


# 원문을 먼저 제공하되 값/ID/근거를 변경하지 않는다. XML 경계 탈출을 막는다.
def serialize_payload(payload):
    ordered = {key: payload[key] for key in ('source_text', 'source_segments', 'source_basis') if key in payload}
    ordered.update({k: v for k, v in payload.items() if k not in ordered})
    # JSON의 유니코드 이스케이프는 해석된 원문 값을 바꾸지 않는다.
    encoded = json.dumps(ordered, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    return encoded.replace('<', r'\u003c').replace('>', r'\u003e').replace('&', r'\u0026')


# 요청 자료와 복구 종류에 맞는 출력 예산을 계산한다.
def output_budget(payload, *, review):
    segments = len(payload.get('source_segments') or [])
    draft = max(len(payload.get('current_draft') or []), len(payload.get('draft') or []),
                len(payload.get('field_review_inventory') or []), len(payload.get('data_review_inventory') or []))
    changes = len(payload.get('changes') or payload.get('repair_targets') or [])
    text_length = len(payload.get('source_text') or '')
    if segments:
        text_length = max(text_length, sum(len(s.get('text', '')) if isinstance(s, dict) else len(str(s))
                                           for s in payload['source_segments']))
    # 추정치는 상한 관리용이며 실제 토큰 수/비용 예측치는 아니다.
    estimate = 4096 + max(segments * (160 if review else 100), text_length * 2) + (draft * 20 if review else 0) + changes * 100
    # 관련 추출은 행/고정 슬롯/원문 번호의 반복 비용이 크다. 기능 수와 실제 슬롯 폭을 추가 반영한다.
    if not review and payload.get('extraction_part') == 'dependent':
        # 변환된 groups 또는 fields/identities 형태의 반복 슬롯 폭을 계산한다.
        groups = payload.get('groups') or {}
        widths = [len(g.get('fields', {})) for g in groups.values() if g.get('identity')]
        if not groups:
            fields = payload.get('fields') or {}
            widths = [sum(p.rpartition('.')[0] == group for p in fields) for group in (payload.get('identities') or {})]
        catalog = len(payload.get('feature_catalog') or [])
        # 원문 구간과 기능 수를 대리 지표로 사용한다. 실제 사용량은 진단 로그로 확인한다.
        estimate += max(segments * 120, catalog * 350) + sum(widths) * max(segments, catalog) * 4
    # 최초 전체 추출은 반복 필드 출력이 많아 한 번의 응답에 여유를 둔다.
    if not review and payload.get('extraction_part') == 'all':
        estimate = max(estimate, 16384)
    target = next((n for n in (8192, 16384, 32768, OUTPUT_LIMIT) if n >= estimate), OUTPUT_LIMIT)
    feedback = payload.get('recovery_feedback') or {}
    if feedback.get('kind') == 'response_length' or feedback.get('response_length_recovery') is True:
        target = min(OUTPUT_LIMIT, target * 2)
    return target


