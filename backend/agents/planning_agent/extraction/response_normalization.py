# 추출·수정·검토 응답의 중복과 표기 차이를 기존 내부 계약에 맞게 정리한다.

# 추출 및 수정 흐름의 정규화. 공통 모델 정규화의 기존 이름을 유지한다.
from core.response_normalization import unique, unique_models, normalize_model_response

# 허용되는 여러 줄 텍스트 필드 목록
# 다른 문자열 필드는 여러 원소를 합치면 뜻이 바뀔 수 있어 자동 결합하지 않음
MULTILINE_TEXT_FIELDS = frozenset({
    'overview.summary',
    'user_problem.target_users', 'user_problem.usage_context',
    'user_problem.current_method', 'user_problem.pain_points',
    'goals.expected_change', 'goals.metrics.measurement_method',
    'release_scope.features.behavior_and_value',
    'release_scope.tech_stack.reason',
    'release_scope.service_components_and_integrations',
    'release_scope.access_install_and_run',
    'user_experience.flow', 'user_experience.screens.displayed_information',
    'user_experience.screens.user_action',
    'policies.eligibility_and_permissions', 'policies.behavior_and_state_changes',
    'policies.exceptions.system_response', 'policies.exceptions.user_guidance',
    'policies.exceptions.recovery',
    'data_rules.fields.purpose', 'data_rules.fields.source',
    'data_rules.fields.format_and_structure',
    'data_rules.storage_and_management', 'data_rules.input_validation',
    'data_rules.error_and_integrity_handling',
    'release_plan.milestones.owner', 'release_plan.milestones.deliverable',
    'release_plan.milestones.completion_criteria',
    'release_plan.glossary_and_references.definition',
})

# 최초 요구사항 초안에서 필드의 자료형 맞춤. 변환값, 변환사유, 오류코드 반환
# 최초 추출값의 중복과 허용된 형식 차이를 정리한다.
def normalize_initial_value(path, kind, value):
    if value is None:
        return None, None, None
    if kind == 'bool':
        return (value, None, None) if type(value) is bool else (value, None, 'wrong_value_type')
    if kind == 'text':
        if isinstance(value, str):
            return value, None, None
        if isinstance(value, list) and all(isinstance(s, str) and s.strip() for s in value) and value:
            if len(value) == 1:
                return value[0], 'singleton_list_to_text', None
            if path in MULTILINE_TEXT_FIELDS and all(s.splitlines() == [s] for s in value):
                return '\n'.join(value), 'ordered_lines_to_text', None
        return value, None, 'wrong_value_type'
    if kind == 'list':
        if isinstance(value, str) and value.strip():
            return [value], 'text_to_singleton_list', None
        if isinstance(value, list) and all(isinstance(s, str) and s.strip() for s in value):
            return unique(value), 'duplicate_list_items' if len(set(value)) != len(value) else None, None
        return value, None, 'wrong_value_type'
    return value, None, 'wrong_value_type'

# 사용자의 추가/수정 요청을 담은 TurnPlan 정리. 이미 저장된 State와 비교할 수 있지만 새 사실을 만들어내지는 않음
# 변경 계획에서 중복과 기존 대상의 표기를 정규화한다.
def normalize_turn_plan(plan, template, before=None, known_questions=None):
    from core.planning_schema import IDENTITIES, SYSTEM_OWNED_PATHS, row_matches
    result = plan.model_copy(deep=True)
    issues, conversions = [], []
    question_lookup = {key.casefold(): key for key in (known_questions or {})}

    # 요청에 적힌 행 이름을 실제 State의 행 ID로 연결
    def normalize_item(path, item):
        if before is None or item is None or path.rpartition('.')[0] not in template.rows:
            return item
        matches = row_matches(before,path.rpartition('.')[0],item)
        return next(iter(matches)) if len(matches)==1 else item
    
    # 질문이나 요청의 수정 대상(Target) 안에 든 행 참조 정리
    def normalize_target(target):
        if target is None:
            return None
        item=normalize_item(target.path,target.item)
        return target.model_copy(update={'item':item}) if item!=target.item else target
    for decision in result.question_decisions:
        decision.question_id=question_lookup.get(decision.question_id.casefold(),decision.question_id)
        decision.target=normalize_target(decision.target)
    result.question_decisions=unique_models(result.question_decisions)
    result.clarification_target=normalize_target(result.clarification_target)
    for i, op in enumerate(result.operations):
        prefix = f'operation[{i}]'
        op.quotes=unique(op.quotes)
        op.evidence_refs=unique(op.evidence_refs)
        if op.action == 'remove_item' and op.path in template.rows:
            old = op.path
            op.path = f'{old}.{IDENTITIES[old]}'
            conversions.append({'operation_index':i,'conversion':'collection_to_identity_path'})
        if op.reply_to is not None:
            op.reply_to=question_lookup.get(op.reply_to.casefold(),op.reply_to)
        original_item=op.item
        op.item=normalize_item(op.path,op.item)
        if op.item!=original_item:
            conversions.append({'operation_index':i,'conversion':'existing_row_reference'})
        if op.path not in template.fields or op.path in SYSTEM_OWNED_PATHS:
            issues.append(prefix+':invalid_field')
            continue
        if op.previous_text is not None and op.action != 'replace':
            issues.append(prefix+':previous_text_requires_replace')
        if op.action in ('clear','remove_item'):
            if op.value is not None:
                issues.append(prefix+':clear_or_delete_requires_null')
            continue
        kind = template.fields[op.path]
        normalized, conversion, error = normalize_initial_value(op.path,kind,op.value)
        if op.previous_text is not None and conversion == 'ordered_lines_to_text':
            error = 'ambiguous_partial_edit_value'
        if error or normalized is None or (isinstance(normalized,str) and not normalized.strip()):
            issues.append(prefix+':'+(error or 'turn_value_type_mismatch'))
            continue
        strings = [normalized] if isinstance(normalized,str) else normalized if isinstance(normalized,list) else []
        if any(not v.strip() or '\x00' in v for v in strings):
            issues.append(prefix+':invalid_turn_text_value')
            continue
        op.value = normalized
        if op.action == 'extend' and kind == 'list' and not normalized:
            issues.append(prefix+':extend_requires_nonempty_list')
        if conversion:
            conversions.append({'operation_index':i,'conversion':conversion})
        if op.action == 'extend' and op.previous_text is None and before is not None:
            from core.planning_schema import Target
            old = before.cells.get(Target(path=op.path,item=op.item).key())
            if old is None or old.value in (None, ''):
                parent, _, leaf=op.path.rpartition('.')
                if kind == 'text' and parent in template.rows and IDENTITIES.get(parent)==leaf and op.item not in before.rows:
                    op.action='record'
                    conversions.append({'operation_index':i,'conversion':'new_identity_extend_to_record'})
                if kind == 'bool':
                    op.action='record'
                    conversions.append({'operation_index':i,'conversion':'unset_bool_extend_to_record'})
            elif kind == 'bool':
                if old.value == normalized:
                    op.action='record'
                    conversions.append({'operation_index':i,'conversion':'identical_bool_extend_to_record'})
                else:
                    issues.append(prefix+':extend_bool_requires_explicit_replace')
    return result, issues, conversions

# 검토 결과의 행 이름과 값 형식 정리. 수정 허용 범위를 넓히거나 오류를 삭제하지는 않음
# 독립 변경 검토의 중복 참조와 표기 차이를 정리한다.
def normalize_turn_review(review, template, before, candidate, aliases=None):
    from core.planning_schema import row_matches, FEATURE_LINK_PATHS, Target
    result=review.model_copy(deep=True)

    # 검토 결과의 행 이름을 State에서 사용하는 실제 식별자로 바꿈
    def canonical_item(path,item):
        parent=path.rpartition('.')[0]
        if item is None or parent not in template.rows:
            return item
        if item in candidate.rows and candidate.rows[item].path==parent:
            return item
        if item in before.rows and before.rows[item].path==parent:
            return item
        matches=row_matches(candidate,parent,item,aliases)|row_matches(before,parent,item)
        return next(iter(matches)) if len(matches)==1 else item

    # 검토 기록에 적힌 값을 자료형과 기능 연결 규칙에 맞게 정리
    def canonical_value(path,item,value):
        if path not in template.fields or value is None:
            return value
        normalized,_,error=normalize_initial_value(path,template.fields[path],value)
        if error:
            return value
        if path in FEATURE_LINK_PATHS and isinstance(normalized,list):
            mapped=[]
            for ref in normalized:
                matches=row_matches(candidate,'release_scope.features',ref,aliases)
                if len(matches)!=1 or next(iter(matches)) not in candidate.public_ids:
                    return value
                mapped.append(candidate.public_ids[next(iter(matches))])
            normalized=unique(mapped)
        return normalized
    keys=[]
    for key in result.reviewed_targets:
        path,sep,item=key.partition('@')
        if sep and item and path in template.fields and path.rpartition('.')[0] in template.rows:
            key=Target(path=path,item=canonical_item(path,item)).key()
        keys.append(key)
    result.reviewed_targets=unique(keys)
    for receipt in result.field_reviews:
        receipt.target.item=canonical_item(receipt.target.path,receipt.target.item)
        # 내보낸 빈 목록([])과 내부에서 명시적으로 제거된 목록(None)은 같은
        # 삭제 결과를 나타낸다. 항목별 삭제 근거 검사는 field_audit가 그대로 수행한다.
        key = Target(path=receipt.target.path, item=receipt.target.item).key()
        prior = before.cells.get(key)
        if (receipt.status == 'cleared' and receipt.value == []
                and template.fields.get(receipt.target.path) == 'list'
                and prior is not None and isinstance(prior.value, list)
                and key not in candidate.cells):
            receipt.value = None
        if not receipt.items and not isinstance(receipt.value,list):
            receipt.value=canonical_value(receipt.target.path,receipt.target.item,receipt.value)
        elif template.fields.get(receipt.target.path)=='text' and not receipt.items:
            receipt.value=canonical_value(receipt.target.path,receipt.target.item,receipt.value)
    for audit in result.data_reviews:
        audit.item=canonical_item('data_rules.fields.name',audit.item)
        for check in audit.checks:
            check.value=canonical_value('data_rules.fields.'+check.field,audit.item,check.value)
            # 조건부 필수의 근거는 기존 purpose 또는 명시 이름을 가진 입력 검증 규칙에 있다.
            # 변경되지 않은 조건을 인용한 null 영수증만 내부 감사 계약으로 정규화한다.
            if check.field == 'required':
                _normalize_preserved_conditional_required(check, audit.item, before, candidate)
    result.field_reviews=unique_models(result.field_reviews)
    result.data_reviews=unique_models(result.data_reviews)
    return result

# 기존 조건부 필수 규칙과 필수 여부 값이 충돌하지 않도록 정리한다.
def _normalize_preserved_conditional_required(check, item, before, candidate):
    from core.data_requirement_read import conditional_statements, named_conditional_lines
    from core.planning_logic import locate
    import re

    if (check.status not in ('not_stated', 'stated') or check.value is not None
            or check.source_refs or not check.quotes):
        return
    required_key = f'data_rules.fields.required@{item}'
    old_required, new_required = before.cells.get(required_key), candidate.cells.get(required_key)
    if old_required != new_required or (new_required and new_required.value is not None):
        return
    old_row, new_row = before.rows.get(item), candidate.rows.get(item)
    if not old_row or not new_row or old_row.label != new_row.label:
        return
    sources = []
    purpose_key = f'data_rules.fields.purpose@{item}'
    old_purpose = before.cells.get(purpose_key)
    if old_purpose and old_purpose == candidate.cells.get(purpose_key):
        sources.append((conditional_statements({'required': None, 'purpose': old_purpose.value}), old_purpose.evidence, False))
    old_policy, new_policy = before.cells.get('data_rules.input_validation'), candidate.cells.get('data_rules.input_validation')
    if old_policy and new_policy:
        old_lines = named_conditional_lines(old_row.label, old_policy.value)
        new_lines = named_conditional_lines(new_row.label, new_policy.value)
        if old_lines and old_lines == new_lines:
            conditions = conditional_statements({'required': None, 'name': old_row.label}, '\n'.join(old_lines))
            sources.append((conditions, old_policy.evidence, True))
    for quote in check.quotes:
        body = re.sub(r'^\s*필수\s*여부\s*[:：]\s*', '', quote).strip().rstrip('.。')
        if body.startswith(old_row.label + ':'):
            body = body[len(old_row.label)+1:].strip()
        if not any(any(' '.join(body.split()) == ' '.join(condition.split()) for _, condition in conditions)
                   and any(ref.start >= 0 and ref.end-ref.start == len(ref.quote)
                           and (locate(ref.quote, quote) is not None or (named and locate(ref.quote, body) is not None
                                and (locate(ref.quote, old_row.label) is not None
                                     or locate(ref.quote, '필수 여부: '+body) is not None)))
                           for ref in evidence) for conditions, evidence, named in sources):
            return
    check.status = 'not_stated'
    check.quotes = []


# 숫자 하나만 바꾸는 정확한 부분 교체를 식별한다. 다른 문장/조건 변경은 허용하지 않는다.
def numeric_fragment_change(op, before):
    import re
    from core.planning_schema import Target
    from core.planning_logic import replace_text_fragment, Rejected

    if op.action != 'replace' or not op.previous_text or not isinstance(op.value, str):
        return None
    old = before.cells.get(Target(path=op.path, item=op.item).key())
    if not old or not isinstance(old.value, str):
        return None
    try:
        revised = replace_text_fragment(old.value, op.previous_text, op.value)
    except Rejected:
        return None
    pattern = r'\d+(?:[.,]\d+)*'
    old_numbers = re.findall(pattern, old.value)
    new_numbers = re.findall(pattern, revised)
    if (len(old_numbers) != len(new_numbers)
            or re.split(pattern, old.value) != re.split(pattern, revised)):
        return None
    changes = [(a, b) for a, b in zip(old_numbers, new_numbers) if a != b]
    return changes[0] if len(changes) == 1 else None


# 명시적인 사용자 확인 답변이 해당 숫자 변경의 근거인지 확인한다.
def confirmed_numeric_support(op, anchor_op, before, text):
    import re
    from core.planning_logic import locate, replace_text_fragment, Rejected
    from core.planning_schema import Target

    change = numeric_fragment_change(anchor_op, before)
    if not change or numeric_fragment_change(op, before) != change:
        return False
    row = before.rows.get(anchor_op.item or '')
    if not row or not locate(text, row.label):
        return False
    if not re.search(r'변경|수정|정정|바꾸|바꿔|늘려|줄여|높여|낮춰|조정|change|replace|update', text, re.I):
        return False
    new_number = change[1]
    if not any(locate(quote, new_number) is not None for quote in op.quotes):
        return False
    if not any(locate(quote, new_number) is not None and locate(quote, row.label) is not None
               for quote in anchor_op.quotes):
        return False
    if op.item == anchor_op.item:
        return True
    # 다른 행의 우연히 같은 숫자는 변경하지 않는다. 공통 정책의 같은 줄에
    # 실제 대상 이름과 변경값이 존재할 때만 종속 변경을 허용한다.
    if op.item is not None:
        return False
    old = before.cells.get(Target(path=op.path).key())
    if not old or not isinstance(old.value, str):
        return False
    try:
        revised = replace_text_fragment(old.value, op.previous_text, op.value)
    except Rejected:
        return False
    old_lines, new_lines = old.value.splitlines(), revised.splitlines()
    if len(old_lines) != len(new_lines):
        return False
    changed_lines = [(a, b) for a, b in zip(old_lines, new_lines) if a != b]
    return (len(changed_lines) == 1 and locate(changed_lines[0][0], row.label) is not None
            and locate(changed_lines[0][1], row.label) is not None)


# 질문 답변에 따라 추가로 생성된 작업을 안전한 형태로 만듦. 기존 내용의 무단 교체/삭제는 차단
# 추가 근거 작업을 기존 변경 작업 계약에 맞게 정리한다.
def normalize_supporting_operation(op, template, before):
    from core.planning_schema import Target, FEATURE_LINK_PATHS, row_matches
    from core.planning_logic import NUMBER, locate
    import re
    if op.action in ('record','answer','extend'):
        return [], None
    if op.action != 'replace':
        return ['supporting_answer_cannot_delete_or_replace'], None
    old = before.cells.get(Target(path=op.path,item=op.item).key())
    if old is None or old.value is None:
        if op.previous_text is not None:
            return ['supporting_replacement_requires_existing_value'], None
        op.action='record'
        return [], 'supporting_unset_replace_to_record'
    if op.value == old.value and (op.previous_text is None or op.previous_text == old.value):
        op.action='record'
        op.previous_text=None
        return [], 'supporting_identical_replace_to_record'
    if isinstance(old.value,str) and op.path in MULTILINE_TEXT_FIELDS and isinstance(op.value,str):
        if op.previous_text is None and op.value.startswith(old.value+'\n') and op.value[len(old.value)+1:].strip():
            op.action='extend'
            op.value=op.value[len(old.value)+1:]
            return [], 'supporting_text_prefix_to_extend'
        fragment=op.previous_text
        if not fragment or old.value.count(fragment)!=1:
            return ['supporting_replacement_requires_unique_previous_text'], None
        position=old.value.index(fragment)
        if locate(old.value,fragment)!=(position,position+len(fragment)):
            return ['supporting_replacement_requires_unique_previous_text'], None
        from core.planning_logic import replace_text_fragment, Rejected
        try:
            revised=replace_text_fragment(old.value,fragment,op.value)
        except Rejected:
            return ['supporting_replacement_invalid_fragment_scope'], None
        if not set(re.findall(NUMBER,old.value)) <= set(re.findall(NUMBER,revised)):
            return ['supporting_replacement_removes_existing_numeric_condition'], None
        return [], None
    if isinstance(old.value,list) and isinstance(op.value,list) and op.previous_text is None:
        values=op.value
        if op.path in FEATURE_LINK_PATHS:
            mapped=[]
            for ref in values:
                matches=row_matches(before,'release_scope.features',ref)
                if len(matches)>1:
                    return ['supporting_replacement_ambiguous_feature'], None
                if matches:
                    rid=next(iter(matches))
                    if rid not in before.public_ids:
                        return ['supporting_replacement_unknown_feature'], None
                    mapped.append(before.public_ids[rid])
                else:
                    mapped.append(ref)
            values=mapped
        if set(old.value)<=set(values) and values:
            op.action='extend'
            return [], 'supporting_list_superset_to_extend'
        return ['supporting_replacement_removes_existing_list_member'], None
    return ['supporting_answer_cannot_delete_or_replace'], None
