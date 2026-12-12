# 긴 최초 입력을 영역별로 추출하고 정확한 원문 번호와 기능 목록을 다음 단계에 전달한다.

from core.planning_logic import review_segments
from core.planning_schema import SYSTEM_OWNED_PATHS

# 긴 구간만 두 번에 나누고, 짧은 자연어 입력의 기존 호출 수는 유지한다.
LONG_SOURCE_CHARS = 3000
LONG_SOURCE_SEGMENTS = 35
DEPENDENT_GROUPS = frozenset({'user_experience', 'user_experience.screens',
                              'policies.exceptions', 'data_rules', 'data_rules.fields',
                              'release_plan', 'release_plan.milestones',
                              'release_plan.glossary_and_references'})


# 공식 양식은 상호 참조하는 하나의 문서로 검토한다. 일반 텍스트의 기존 구간 처리는 유지한다.
def initial_source_windows(text, *, trace=None):
    from storage.file_reader import windows
    from storage.template_validator import TemplateFormatError, validate_template
    try:
        validate_template(text)
    except TemplateFormatError:
        yield from windows(text)
        return
    if trace:
        trace('structured_initial_source_plan', {
            'strategy': 'validated_form_whole_source', 'source_length': len(text),
            'source_segments': len(review_segments(text)),
            'extraction_partition': 'fields', 'source_window_count': 1,
        })
    # 추출은 기존 영역 분할과 공급자의 단계별 출력 예산을 사용한다.
    # 원문을 잘라 전체 문서의 미기재 여부를 부분 문맥으로 확정하지 않는다.
    yield 0, len(text)


# 중복 원문 없이 현재 구간의 번호와 정확한 문장을 모델에 전달한다.
def indexed_model_payload(payload):
    from core.object_contract import model_payload
    result = model_payload(payload)
    text = result.pop('source_text')
    result['source_segments'] = [{'index': i, 'text': sentence}
                                 for i, sentence in enumerate(review_segments(text))]
    return result


# 템플릿 필드 집합을 겹치지 않게 분할한다. 템플릿 변경 시 분할 불가하면 기존 단일 호출을 사용한다.
def initial_partitions(payload):
    fields = payload['fields']
    identities = payload['identities']
    text = payload['source_text']
    if len(text) < LONG_SOURCE_CHARS and len(review_segments(text)) < LONG_SOURCE_SEGMENTS:
        return [dict(payload, extraction_part='all')]
    partitions = []
    for name, dependent in (('core', False), ('dependent', True)):
        selected = {path: kind for path, kind in fields.items()
                    if (path.rpartition('.')[0] in DEPENDENT_GROUPS) == dependent}
        groups = {path.rpartition('.')[0] for path in selected if path not in SYSTEM_OWNED_PATHS}
        rows = {key: value for key, value in identities.items() if key in groups}
        # 동적 계약은 sections와 rows를 모두 요구한다. 비정상 분할을 강제하지 않는다.
        if not rows or not groups.difference(rows):
            return [dict(payload, extraction_part='all')]
        partitions.append(dict(payload, fields=selected, identities=rows, extraction_part=name))
    return partitions


# 실제 첫 응답에서 제공된 기능 키/이름/동작만 전달한다. 공개 ID를 예측하지 않는다.
def feature_catalog(draft):
    grouped = {}
    for field in draft.fields:
        if field.path not in ('release_scope.features.name', 'release_scope.features.behavior_and_value',
                              'release_scope.features.included_in_release', 'release_scope.features.priority'):
            continue
        if not field.local_key:
            continue
        leaf = field.path.rpartition('.')[2]
        row = grouped.setdefault(field.local_key, {'key': field.local_key})
        # 중복 필드의 서로 다른 값을 임의로 골라 관계를 만들지 않는다.
        if leaf in row and row[leaf] != field.value:
            row['conflicting'] = True
        row[leaf] = field.value
    return [row for row in grouped.values() if not row.get('conflicting')
            and isinstance(row.get('name'), str) and row['name'].strip()]


# 영역마다 검증된 응답만 합친 뒤 기존 전체 구조/의미 검증으로 전달한다.
def extract_initial_window(model, payload, budget, trace):
    from core.model_runtime import run_model_stage
    from extraction.structured_contracts import StructuredDraft
    # 기존 테스트/외부 모델 어댑터의 계약은 변경하지 않는다.
    if not getattr(model, 'supports_partitioned_initial', False):
        parts = [payload]
    else:
        parts = initial_partitions(payload)
    combined = []
    form_completion_preserved = False
    for part in parts:
        name = part.get('extraction_part', 'all')
        request = dict(part, revision=0, correction_feedback=[], previous_draft=None)
        if name == 'dependent':
            request['feature_catalog'] = feature_catalog(StructuredDraft(fields=combined))
        if trace and len(parts) > 1:
            trace('structured_initial_extract_part', {'part': name, 'field_count': len(part['fields']),
                  'feature_catalog_count': len(request.get('feature_catalog', []))})
        # 분할 추출 결과가 허용된 영역 밖의 필드를 수정하는지 검사한다.
        def check(candidate):
            # 분할 응답이 다른 영역을 덮어쓰는 것을 금지한다.
            if len(parts) == 1:
                return []
            return ['initial_partition_out_of_scope:'+f.path for f in candidate.fields
                    if f.path not in part['fields'] or f.path in SYSTEM_OWNED_PATHS]
        stage = 'structured_extract' if name == 'all' else 'structured_extract_'+name
        draft = run_model_stage(model.structured_extract, request, StructuredDraft, stage,
                                trace=trace, budget=budget, check=check)
        combined.extend(draft.fields)
        form_completion_preserved |= draft._form_completion_preserved
    result = StructuredDraft(fields=combined)
    result._form_completion_preserved = form_completion_preserved
    if trace and getattr(model, 'supports_partitioned_initial', False):
        # 후속 단계가 바꾼 결과와 최초 응답을 구분하여 진단할 수 있도록 기록한다.
        trace('structured_initial_extracted', {'parts': len(parts), 'field_count': len(combined),
              'draft': result.model_dump(mode='json')})
    return result
