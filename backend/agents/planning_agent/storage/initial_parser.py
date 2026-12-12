# 공식 TXT의 입력값과 원문 위치를 파싱한다.
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date
import re

from core.planning_schema import FEATURE_LINK_PATHS, IDENTITIES, SYSTEM_OWNED_PATHS, Template, identity
from extraction.structured_contracts import StructuredDraft, StructuredField
from storage.file_reader import DocumentInput, decode_text
from storage.template_validator import FormField, _form_spec, scan_template, validate_initial_document

# 섹션과 블록 순서에 관계없이 동일 레이블을 구분한다. 양식/스키마 변경은 명시적으로 검출한다.
_MAPPING = {
    '[개요]': {'프로젝트명': 'overview.project_name', '프로젝트 유형': 'release_scope.project_type',
             '팀명': 'overview.team_name', '팀원': 'overview.team_members', '작성일': 'overview.written_on', '요약': 'overview.summary'},
    '[01 대상 사용자 및 문제]': {'대상 사용자': 'user_problem.target_users', '이용 상황': 'user_problem.usage_context',
                         '현재 방식': 'user_problem.current_method', '문제점': 'user_problem.pain_points', '문제의 근거': 'user_problem.evidence'},
    '[02 목표 및 성공 지표]': {'기대하는 변화': 'goals.expected_change', '지표': 'goals.metrics.name', '현재값': 'goals.metrics.current_value',
                         '목표값': 'goals.metrics.target_value', '측정 방법': 'goals.metrics.measurement_method', '확인 시점': 'goals.metrics.measurement_timing'},
    '[03 주요 기능 및 출시 범위]': {'기능명': 'release_scope.features.name', '핵심 동작': 'release_scope.features.behavior_and_value',
                            '출시 포함': 'release_scope.features.included_in_release', '우선순위': 'release_scope.features.priority', '완료 기준': 'release_scope.features.done_criteria',
                            '제외할 범위': 'release_scope.out_of_scope', '지원 플랫폼': 'release_scope.supported_platforms',
                            '기술 영역': 'release_scope.tech_stack.area', '사용 기술': 'release_scope.tech_stack.choice', '선택 이유': 'release_scope.tech_stack.reason',
                            '구성 요소 및 외부 연동': 'release_scope.service_components_and_integrations', '접근·설치 및 실행': 'release_scope.access_install_and_run'},
    '[04 사용자 흐름 및 화면 구성]': {'사용 흐름': 'user_experience.flow', '화면': 'user_experience.screens.screen_or_step',
                             '표시 정보': 'user_experience.screens.displayed_information', '입력 항목': 'user_experience.screens.input_fields',
                             '사용자 행동': 'user_experience.screens.user_action', '다음 화면': 'user_experience.screens.next_screen',
                             '관련 기능': 'user_experience.screens.related_features', '디자인 링크': 'user_experience.design_links'},
    '[05 기능 정책 및 예외 처리]': {'이용 조건 및 권한': 'policies.eligibility_and_permissions', '동작 규칙 및 상태 변화': 'policies.behavior_and_state_changes',
                            '발생 상황': 'policies.exceptions.condition', '시스템 처리': 'policies.exceptions.system_response',
                            '사용자 안내': 'policies.exceptions.user_guidance', '복구 방법': 'policies.exceptions.recovery',
                            '관련 기능': 'policies.exceptions.related_features', '추가 고려 사항': 'policies.open_considerations'},
    '[06 데이터 요소 및 처리 규칙]': {'데이터 항목': 'data_rules.fields.name', '용도': 'data_rules.fields.purpose', '출처': 'data_rules.fields.source',
                             '형식·구조': 'data_rules.fields.format_and_structure', '필수 여부': 'data_rules.fields.required', '관련 기능': 'data_rules.fields.related_features',
                             '저장 및 관리 규칙': 'data_rules.storage_and_management', '입력·검증 규칙': 'data_rules.input_validation',
                             '오류 및 데이터 무결성 처리': 'data_rules.error_and_integrity_handling'},
    '[07 출시 계획 및 검증]': {'단계': 'release_plan.milestones.stage', '일정': 'release_plan.milestones.schedule', '담당': 'release_plan.milestones.owner',
                         '산출물': 'release_plan.milestones.deliverable', '단계 완료 기준': 'release_plan.milestones.completion_criteria',
                         '출시 전 확인': 'release_plan.pre_launch_checks', '출시 후 확인': 'release_plan.post_launch_checks',
                         '용어': 'release_plan.glossary_and_references.name', '정의': 'release_plan.glossary_and_references.definition', '참고 링크': 'release_plan.glossary_and_references.url'},
}
_ABSENT = frozenset({'없음', '해당 없음', '해당없음', 'none', 'n/a'})
_UNDECIDED = frozenset({'미정', '미확정', '추후 결정', '검토 중', 'tbd'})
_BOOLEANS = {
    'release_scope.features.included_in_release': {'포함': True, '제외': False, '미포함': False, '예': True, '아니오': False, 'true': True, 'false': False},
    'data_rules.fields.required': {'필수': True, '선택': False, '선택 사항': False, '선택사항': False, '필수 아님': False, '예': True, '아니오': False, 'true': True, 'false': False},
}
_ENUM_LISTS = {'overview.team_members', 'release_scope.out_of_scope', 'release_scope.supported_platforms', 'user_experience.screens.input_fields'} | FEATURE_LINK_PATHS
_BULLET = re.compile(r'(?:[-*•]|[0-9]+[.)])\s+(.+)')


# 공식 TXT의 항목 값과 원문 위치 및 처리 상태를 담는다.
@dataclass(frozen=True)
class ParsedSlot:
    field: FormField
    path: str
    row_key: str | None
    raw: str
    start: int
    end: int
    value: str | bool | tuple[str, ...] | None
    status: str
    reason: str = ''
    feature_keys: tuple[str, ...] = ()


# 공식 TXT의 파싱 결과와 확인이 필요한 항목을 관리한다.
@dataclass(frozen=True)
class ParsedForm:
    source: str
    slots: tuple[ParsedSlot, ...]

    # 파서가 확정하지 못해 의미 검토가 필요한 항목을 반환한다.
    @property
    def pending(self) -> tuple[ParsedSlot, ...]:
        return tuple(s for s in self.slots if s.status in {'review', 'undecided'})

    # 공식 양식에서 조건부 필수 데이터 항목을 찾는다.
    def conditional_requirements(self):
        return {s.row_key: s for s in self.slots
                if s.path == 'data_rules.fields.required' and s.row_key
                and s.reason == 'nonliteral_boolean'
                and re.fullmatch(r'[^\r\n.!?;]+(?:\s시|\s때|\s경우|\s상태에서)\s+필수', s.raw.strip())}

    # 데이터 항목명과 조건을 연결한 입력 검증 규칙을 만든다.
    def conditional_rules(self):
        names = {s.row_key: s for s in self.slots if s.path == 'data_rules.fields.name' and s.status == 'literal'}
        return {key: (names[key], condition) for key, condition in self.conditional_requirements().items() if key in names}

    # 사용 기술이 아직 정해지지 않은 기술 영역을 찾는다.
    def pending_technology(self):
        rows = {}
        for slot in self.slots:
            if slot.path.startswith('release_scope.tech_stack.'):
                rows.setdefault(slot.row_key, {})[slot.path.rsplit('.', 1)[-1]] = slot
        result = {}
        for key, row in rows.items():
            area, choice, reason = (row.get(name) for name in ('area', 'choice', 'reason'))
            if not area or not choice or not area.raw.strip() or area.raw.strip().casefold() in _ABSENT | _UNDECIDED:
                continue
            raw = choice.raw.strip()
            if raw and raw.casefold() not in _UNDECIDED:
                continue
            label = f'기술 영역: {area.raw.strip()} / 사용 기술: {raw or "미정(원문 공란)"}'
            if reason and reason.raw.strip():
                label += f' / 선택 이유: {reason.raw.strip()}'
            result[key] = (label, tuple(s for s in (area, choice, reason) if s and s.raw.strip()))
        return result

    # 데이터 항목명과 조건으로 명시적인 조건 문장을 만든다.
    def condition_clause(self, name, condition):
        return f'{name.raw.strip()}: {condition.raw.strip()}'

    # 조건부 필수 규칙의 정확한 원문 위치와 인용을 찾는다.
    def condition_quote(self, name, condition):
        # 같은 조건이 여러 행에 반복될 수 있으므로 항목명이 포함된 전체 구간으로 정확한 원문 위치를 구분한다.
        return self.source[name.field.start:condition.end].strip()

    # 파싱에서 확인된 값을 구조화 요구사항 초안으로 변환한다.
    def draft(self) -> StructuredDraft:
        fields = []
        for s in self.slots:
            if s.status not in {'literal', 'absent'} or s.value is None and not s.feature_keys:
                continue
            if s.path in FEATURE_LINK_PATHS and not s.feature_keys:
                continue
            value = list(s.value) if isinstance(s.value, tuple) else s.value
            fields.append(StructuredField(path=s.path, local_key=s.row_key, value=value,
                                          quotes=[self.source[s.start:s.end]], feature_keys=list(s.feature_keys)))
        by_key = {(f.path, f.local_key): f for f in fields}
        rules = self.conditional_rules()
        if rules:
            path = 'data_rules.input_validation'
            clauses = [self.condition_clause(name, cond) for name, cond in rules.values()]
            quotes = [self.condition_quote(name, cond) for name, cond in rules.values()]
            current = by_key.get((path, None))
            if current is None:
                fields.append(StructuredField(path=path, value='\n'.join(clauses), quotes=quotes))
            else:
                current.value = '\n'.join([current.value, *(c for c in clauses if c not in current.value.splitlines())])
                current.quotes = list(dict.fromkeys([*current.quotes, *quotes]))
        decisions = self.pending_technology()
        if decisions:
            path = 'policies.open_considerations'
            values = [label for label, _ in decisions.values()]
            quotes = [self.source[slots[0].field.start:slots[-1].end].strip() for _, slots in decisions.values()]
            current = by_key.get((path, None))
            if current is None:
                fields.append(StructuredField(path=path, value=list(dict.fromkeys(values)), quotes=list(dict.fromkeys(quotes))))
            else:
                current.value = list(dict.fromkeys([*current.value, *values]))
                current.quotes = list(dict.fromkeys([*current.quotes, *quotes]))
        return StructuredDraft(fields=fields)


# 공식 입력 양식과 저장 스키마의 필드 연결을 검사한다.
def validate_mapping(template: Template) -> None:
    _, spec = _form_spec()
    labels = {(section, label) for section, blocks in spec.items() for block in blocks for label in block}
    mapped = {(section, label) for section, mapping in _MAPPING.items() for label in mapping}
    paths = [path for mapping in _MAPPING.values() for path in mapping.values()]
    if labels != mapped or len(paths) != len(set(paths)) or set(paths) != set(template.fields) - SYSTEM_OWNED_PATHS:
        raise ValueError('최초 입력 양식과 JSON 매핑이 일치하지 않아요.')


# 명확하게 나열된 원문 값을 목록으로 변환한다.
def _enumeration(raw: str, *, allow_internal_and=False) -> tuple[str, ...] | None:
    # 쉼표가 포함된 복합 문장/인용은 임의로 분리하지 않는다. 괄호 내부 쉼표는 보존한다.
    if '\n' in raw or '\r' in raw or any(c in raw for c in '"\'“”‘’'):
        return None
    parts, stack, start = [], [], 0
    pairs = {'(': ')', '[': ']', '{': '}'}
    for i, ch in enumerate(raw):
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in pairs.values():
            if not stack or stack.pop() != ch:
                return None
        elif ch in ',，' and not stack:
            parts.append(raw[start:i].strip())
            start = i + 1
    parts.append(raw[start:].strip())
    if stack or any(not p for p in parts) or len(set(parts)) != len(parts):
        return None
    # 숫자 구분 쉼표, 문장형 조건 및 대안은 의미 검토로 넘긴다.
    if re.search(r'\d[,，]\d|[.!?。！？;；]|(?:^|\s)(?:또는|외|미정|추후|가능하면|조건부)(?:\s|$)|(?:한다|않는다|있다|없다)$', raw):
        return None
    # 제외 범위의 항목은 복합 명사구도 그대로 보존할 수 있다. 이름/플랫폼
    # 목록과 같은 다른 계약에서는 기존 보수적인 분리 규칙을 유지한다.
    if not allow_internal_and and re.search(r'(?:^|\s)및(?:\s|$)', raw):
        return None
    return tuple(parts)


# 원문 항목을 스키마 자료형에 맞게 해석하고 불명확하면 보류한다.
def _value(field: FormField, path: str, kind: str, text: str):
    raw = field.raw(text).strip()
    # 양식의 빈 bullet placeholder는 값이 아니다. 내용이 있는 bullet과 섞이면 검토가 필요하다.
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not raw or path.endswith('.done_criteria') and lines and all(line in {'-', '*', '•'} for line in lines):
        return None, 'blank', ''
    if raw.casefold() in _ABSENT:
        return (() if kind == 'list' else None), 'absent', ''
    if raw.casefold() in _UNDECIDED:
        return None, 'undecided', 'explicit_undecided'
    if kind == 'bool':
        values = _BOOLEANS[path]
        return (values[raw.casefold()], 'literal', '') if raw.casefold() in values else (None, 'review', 'nonliteral_boolean')
    if path == 'policies.open_considerations':
        return None, 'review', 'mixed_policy_or_undecided'
    if path == 'overview.written_on':
        try:
            if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', raw):
                raise ValueError()
            date.fromisoformat(raw)
        except ValueError:
            return None, 'review', 'nonliteral_date'
    if path == 'release_scope.features.priority' and not re.fullmatch(r'P\d+', raw):
        return None, 'review', 'nonliteral_priority'
    if kind == 'text':
        if path == 'release_plan.glossary_and_references.url' and not re.fullmatch(r'https?://[^\s]+', raw):
            return None, 'review', 'nonliteral_url'
        return raw, 'literal', ''
    bullets = [_BULLET.fullmatch(line) for line in lines]
    if bullets and all(bullets):
        values = tuple(m.group(1).strip() for m in bullets)
        if len(set(values)) == len(values):
            return values, 'literal', ''
        return None, 'review', 'duplicate_list_items'
    if any(bullets) or any(line in {'-', '*', '•'} for line in lines):
        return None, 'review', 'mixed_list_format'
    if path in _ENUM_LISTS:
        values = _enumeration(raw, allow_internal_and=path == 'release_scope.out_of_scope')
        return (values, 'literal', '') if values else (None, 'review', 'ambiguous_list')
    if path == 'user_experience.design_links':
        if re.fullmatch(r'https?://[^\s]+', raw):
            return (raw,), 'literal', ''
        return None, 'review', 'nonliteral_url'
    # 설명형 목록은 전체 텍스트를 한 원소로 보존한다. 의미 검증에서만 분리할 수 있다.
    return (raw,), 'literal', ''


# 공식 양식의 TXT를 필드와 반복 행 단위로 파싱한다.
def parse_initial_text(text: str, template: Template) -> ParsedForm:
    validate_mapping(template)
    slots = []
    for field in scan_template(text):
        path = _MAPPING[field.section][field.label]
        parent = path.rpartition('.')[0]
        row_key = f'form:{parent}:{field.occurrence + 1}' if parent in IDENTITIES else None
        raw = field.raw(text)
        left = field.value_start + len(raw) - len(raw.lstrip())
        right = field.value_start + len(raw.rstrip())
        if left > right:
            left = right = field.value_start
        value, status, reason = _value(field, path, template.fields[path], text)
        slots.append(ParsedSlot(field, path, row_key, raw, left, right, value, status, reason))
    # 식별자 없는 행과 중복 행은 후보에서 제외하되 원본 슬롯은 모두 유지한다.
    identities = {s.row_key: s for s in slots if s.row_key and s.path == s.path.rpartition('.')[0] + '.' + IDENTITIES[s.path.rpartition('.')[0]]}
    keys = Counter((s.path, identity(s.value)) for s in identities.values() if s.status == 'literal' and isinstance(s.value, str))
    blocked = {key for key, s in identities.items() if s.status != 'literal' or not isinstance(s.value, str) or keys[(s.path, identity(s.value))] != 1}
    features = {s.value: key for key, s in identities.items() if key not in blocked and s.path == 'release_scope.features.name'}
    result = []
    for s in slots:
        if s.row_key in blocked and s.status != 'blank':
            s = replace(s, status='review', reason='missing_or_duplicate_row_identity')
        elif s.path in FEATURE_LINK_PATHS and s.status == 'literal':
            names = s.value
            if isinstance(names, tuple) and all(name in features for name in names):
                s = replace(s, value=None, feature_keys=tuple(features[name] for name in names))
            else:
                s = replace(s, status='review', reason='unresolved_feature_reference')
        result.append(s)
    return ParsedForm(text, tuple(result))


# 등록된 최초 TXT를 검증하고 요구사항 항목으로 변환한다.
def parse_initial_document(document: DocumentInput, template: Template) -> ParsedForm:
    validate_initial_document(document)
    # 좌표는 BOM 제거 후 디코딩한 원본 기준이다. 공백을 제거한 분석용 문자열 기준이 아니다.
    return parse_initial_text(decode_text(document.raw), template)
