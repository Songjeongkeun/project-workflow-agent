# 단일 필드 기반 최초 추출의 구조 계약을 검증한다. 기록된 입력·응답은 실행 데이터로 그대로 유지한다.

import json
import unittest
from copy import deepcopy
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from pydantic import ValidationError

from core.model_runtime import ModelError, RecoveryBudget
from core.object_contract import (
    CORRECT_PROMPT, EXTRACT_PROMPT, INITIAL_FIELD_GUIDANCE, STRUCTURAL_CORRECT_PROMPT,
    InitialSlotDraft, initial_slot_contract, reject_duplicate_initial_json_keys,
    to_initial_slot_draft, typed_contract,
)
from core.planning_logic import Source, review_segments
from core.planning_schema import IDENTITIES, ProjectState, SYSTEM_OWNED_PATHS, Template, validate_state
from extraction.initial_strategy import extract_initial_window, initial_partitions, LONG_SOURCE_SEGMENTS
from extraction.structured_initial import StructuredDraft, StructuredVerdict, inspect_candidate, ingest_initial

ROOT = Path(__file__).resolve().parents[1]
F = 'release_scope.features.'
S = 'user_experience.screens.'
D = 'data_rules.fields.'
E = 'policies.exceptions.'
TEXT = ('회원은 자료를 신청하고 검토자는 승인한다. '
        '회원은 다른 회원의 비공개 신청을 볼 수 없다. '
        '신청 화면에는 자료 번호 입력란이 있다. '
        '자료 번호는 항상 필수다. '
        '철회할 때만 철회 사유를 입력해야 한다. '
        '중복 신청이면 기존 신청번호를 안내한다. '
        '신청 마감 후에는 접수하지 않고 마감 사유를 안내한다. '
        '신청 정보는 14일 후 삭제한다. '
        '감사 기록은 2년 보관한다. '
        '자료 신청과 검토 승인은 P0다. '
        '통계는 P1이고 이번 출시에서 제외한다. '
        '프로젝트 전체 완료 조건은 신청부터 검토 승인까지 정상 흐름이 완료되는 것이다. '
        '출시 일정은 3주다. '
        '연락 방식은 추후 결정한다. '
        '자료 번호는 회원이 직접 입력한다. '
        '검토자 이름을 저장한다. '
        '신청 화면에서 확인 화면으로 이동한다. '
        '정상 신청 상태는 검토 대기다. '
        '개발팀 참여자는 김개발이다. '
        '자료 신청 기능의 개별 완료 조건은 자료 번호 입력이 가능해야 한다는 것이다.')
SEG = review_segments(TEXT)


def slot(value, *refs, mode='set', quotes=()):
    return {'value': value, 'quotes': list(quotes), 'source_refs': list(refs), 'mode': mode}


def allowed_groups(fields):
    groups = {}
    for path in fields:
        if path not in SYSTEM_OWNED_PATHS:
            group, _, leaf = path.rpartition('.')
            groups.setdefault(group, []).append(leaf)
    return groups


def blank_response(fields, identities):
    return {'sections': {g: dict.fromkeys(leaves) for g, leaves in allowed_groups(fields).items()
                         if g not in identities}, 'rows': []}


def row(fields, collection, key, facts):
    return {'collection': collection, 'key': key,
            'facts': {**dict.fromkeys(allowed_groups(fields)[collection]), **facts}}


def load_adapter():
    # Claude SDK는 실제 요청 시에만 로드한다. 모의 호출에서도 운영 어댑터를 그대로 사용한다.
    from planning_agent import ClaudeExtractor
    return ClaudeExtractor


def decode_claude_payload(kwargs):
    content = kwargs['messages'][-1]['content']
    prefix, suffix = '<input_data format="json">\n', '\n</input_data>'
    assert content.startswith(prefix) and content.endswith(suffix)
    return json.loads(content[len(prefix):-len(suffix)])


def claude_system_text(kwargs):
    value = kwargs['system']
    if isinstance(value, str):
        return value
    assert isinstance(value, list) and value
    assert all(block['type'] == 'text' and isinstance(block['text'], str) for block in value)
    return ''.join(block['text'] for block in value)


def assert_wire_contract(case, kwargs, schema):
    from core.claude_runtime import compact_schema
    if 'output_config' in kwargs:
        case.assertEqual(kwargs['output_config']['format']['schema'], schema.model_json_schema())
    else:
        sent = claude_system_text(kwargs).split('<response_schema>\n', 1)[1].split('\n</response_schema>', 1)[0]
        case.assertEqual(json.loads(sent), compact_schema(schema.model_json_schema()))


def claude_message(content, *, model=None, stop_reason='end_turn', usage=None):
    return SimpleNamespace(content=[SimpleNamespace(type='text', text=content)],
                           stop_reason=stop_reason, model=model, usage=usage)


def attach_claude_client(model, handler):
    from core.claude_runtime import ClaudeRuntime, ClaudeSettings
    @contextmanager
    def stream(**kwargs):
        response = handler(**kwargs)
        yield SimpleNamespace(get_final_message=lambda: response)
    model.__dict__['runtime'] = ClaudeRuntime(ClaudeSettings(),
        client=SimpleNamespace(messages=SimpleNamespace(stream=stream)), schema_transform=lambda schema: schema)
    return model


class SlotExtractionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.Adapter = load_adapter()

    def setUp(self):
        self.template = Template(ROOT/'templates'/'planning-template.json')
        self.fields = self.template.fields
        self.payload = {'source_text': TEXT, 'previous_context': '', 'fields': self.fields,
                        'identities': IDENTITIES, 'existing': self.template.export(ProjectState())}
        self.long_payload = dict(self.payload, source_text=TEXT+' '+('참고 설명이다. '*LONG_SOURCE_SEGMENTS))
        self.schema = initial_slot_contract(self.fields, IDENTITIES)

    def blank(self):
        return blank_response(self.fields, IDENTITIES)

    def convert(self, raw, source_text=TEXT):
        return to_initial_slot_draft(self.schema.model_validate(raw), source_text=source_text)

    def inspect(self, raw, text=TEXT, base=None):
        return inspect_candidate(self.template, base or ProjectState(), self.convert(raw, text), Source(text), 0, len(text))

    def adapter(self, parse):
        model = self.Adapter()
        return attach_claude_client(model, parse)

    def test_new_contract_is_initial_only_and_strict_objects(self):
        self.assertTrue(issubclass(self.schema, InitialSlotDraft))
        old, patch_schema = typed_contract(self.fields, IDENTITIES, indexed=True)
        self.assertFalse(issubclass(old, InitialSlotDraft))
        self.assertFalse(issubclass(patch_schema, InitialSlotDraft))
        schema = self.schema.model_json_schema()
        for obj in [schema, *schema['$defs'].values()]:
            if obj.get('type') == 'object':
                self.assertEqual(set(obj['properties']), set(obj['required']))
                self.assertIs(obj['additionalProperties'], False)
        self.assertEqual(self.convert(self.blank()).fields, [])
        self.assertIs(self.schema, initial_slot_contract(self.fields, IDENTITIES))

    def test_partitions_cover_exact_template_and_exclude_system_slots(self):
        parts = initial_partitions(self.long_payload)
        self.assertEqual([p['extraction_part'] for p in parts], ['core', 'dependent'])
        self.assertEqual(set(parts[0]['fields']) | set(parts[1]['fields']), set(self.fields))
        self.assertFalse(set(parts[0]['fields']) & set(parts[1]['fields']))
        for part in parts:
            schema = initial_slot_contract(part['fields'], part['identities'])
            raw = blank_response(part['fields'], part['identities'])
            self.assertFalse(to_initial_slot_draft(schema.model_validate(raw), source_text=TEXT).fields)
            props = schema.model_json_schema()['$defs']
            for group, leaves in allowed_groups(part['fields']).items():
                self.assertEqual(set(props['InitialSlots_'+group.replace('.', '_')]['properties']), set(leaves))
            all_keys = {k for g in props.values() for k in g.get('properties', {})}
            self.assertNotIn('id', all_keys)
            self.assertNotIn('origin', all_keys)

    def test_old_fact_array_and_extra_section_field_rejected(self):
        for raw in ({'sections': [], 'rows': []}, self.blank()):
            if isinstance(raw['sections'], dict):
                raw['sections']['overview']['unexpected'] = slot('금지', 0)
            with self.subTest(raw=raw):
                with self.assertRaises(ValidationError): self.schema.model_validate(raw)

    def test_out_of_partition_field_and_row_rejected(self):
        first, second = initial_partitions(self.long_payload)
        schema = initial_slot_contract(first['fields'], first['identities'])
        for bad in ('section', 'row'):
            raw = blank_response(first['fields'], first['identities'])
            if bad == 'section': raw['sections']['data_rules'] = {'storage_and_management': slot('14일', 7)}
            else: raw['rows'].append(row(second['fields'], S[:-1], 's', {'screen_or_step': slot('신청 화면', 2)}))
            with self.subTest(bad=bad), self.assertRaises(ValidationError): schema.model_validate(raw)

    def test_missing_or_null_row_identity_rejected(self):
        for missing in (True, False):
            raw = self.blank(); item = row(self.fields, F[:-1], 'f', {'behavior_and_value': slot('자료 신청', 0)})
            if missing: item['facts'].pop('name')
            raw['rows'].append(item)
            with self.subTest(missing=missing), self.assertRaises(ValidationError): self.schema.model_validate(raw)

    def test_system_id_and_tech_origin_not_model_writable(self):
        for group, bad_leaf, identity_leaf in ((F[:-1], 'id', 'name'), ('release_scope.tech_stack', 'origin', 'choice')):
            raw = self.blank(); raw['rows'].append(row(self.fields, group, 'f', {identity_leaf: slot('자료', 0), bad_leaf: slot('임의', 0)}))
            with self.subTest(group=group), self.assertRaises(ValidationError): self.schema.model_validate(raw)

    def test_strict_slot_types(self):
        for bad in (True, 3, [], None):
            raw = self.blank(); raw['sections']['overview']['summary'] = slot(bad, 0)
            with self.subTest(bad=bad), self.assertRaises(ValidationError): self.schema.model_validate(raw)
        for bad in ('false', 0, [], None):
            raw = self.blank(); raw['rows'].append(row(self.fields, F[:-1], 'f', {'name': slot('자료', 0), 'included_in_release': slot(bad, 10)}))
            with self.subTest(bad=bad), self.assertRaises(ValidationError): self.schema.model_validate(raw)

    def test_invalid_append_on_identity_bool_and_link_rejected(self):
        for group, leaf, identity_leaf, value in ((F[:-1], 'name', 'name', '자료'), (F[:-1], 'included_in_release', 'name', True),
                                                   (S[:-1], 'related_features', 'screen_or_step', ['f'])):
            raw = self.blank(); raw['rows'].append(row(self.fields, group, 'r', {identity_leaf: slot('자료', 0), leaf: slot(value, 0, mode='append')}))
            with self.subTest(leaf=leaf), self.assertRaises(ValidationError): self.schema.model_validate(raw)

    def test_false_true_null_and_empty_list_are_distinct(self):
        raw = self.blank()
        raw['sections']['overview']['team_members'] = slot([], 18)
        raw['rows'] = [row(self.fields, D[:-1], 'n', {'name': slot('자료 번호', 3), 'required': slot(True, 3)}),
                       row(self.fields, D[:-1], 'opt', {'name': slot('선택값', 4), 'required': slot(False, 4)}),
                       row(self.fields, D[:-1], 'reason', {'name': slot('철회 사유', 4), 'purpose': slot('철회할 때만 필수', 4)})]
        fields = self.convert(raw).fields
        by = {(f.path, f.local_key): f.value for f in fields}
        self.assertIs(by[D+'required', 'n'], True)
        self.assertIs(by[D+'required', 'opt'], False)
        self.assertNotIn((D+'required', 'reason'), by)
        self.assertEqual(by['overview.team_members', None], [])

    def test_numbered_evidence_and_direct_quote_fallback_unchanged(self):
        raw = self.blank(); raw['sections']['overview']['summary'] = slot('신청과 검토', 0, 1, 0, quotes=[SEG[0]])
        draft = self.convert(raw)
        self.assertEqual(draft.fields[0].quotes, SEG[:2])
        raw['sections']['overview']['summary'] = slot('신청과 검토', quotes=[SEG[0]])
        self.assertEqual(self.convert(raw).fields[0].quotes, [SEG[0]])

    def test_bad_source_ref_and_bad_literal_are_not_silently_ignored(self):
        for invalid in (-1, len(SEG)):
            raw = self.blank(); raw['sections']['overview']['summary'] = slot('자료', invalid)
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'invalid_initial_source_ref'): self.convert(raw)
        for invalid in (True, '0', 1.5):
            raw = self.blank(); raw['sections']['overview']['summary'] = slot('자료', invalid)
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError): self.convert(raw)
        for evidence in (slot('자료'), slot('자료', 0, quotes=['원문에 없는 인용'])):
            raw = self.blank(); raw['sections']['overview']['summary'] = evidence
            _, report = self.inspect(raw)
            self.assertTrue(report.issues)

    def test_raw_json_duplicate_key_rejected_including_nested_slots(self):
        for text in ('{"sections":{},"sections":{},"rows":[]}',
                     '{"sections":{"overview":{"summary":null,"summary":null}},"rows":[]}',
                     '{"rows":[{"facts":{"required":{"value":true,"value":false}}}]}'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'duplicate_initial_json_key'): reject_duplicate_initial_json_keys(text)
        reject_duplicate_initial_json_keys('{"a":{"value":1},"b":{"value":2}}')

    def test_consolidated_scalar_keeps_all_facts_and_evidence(self):
        raw = self.blank(); value = '신청 정보는 14일 후 삭제한다. 감사 기록은 2년 보관한다.'
        raw['sections']['data_rules']['storage_and_management'] = slot(value, 7, 8)
        result, report = self.inspect(raw)
        self.assertFalse(report.issues)
        cell = result.state.cells['data_rules.storage_and_management']
        self.assertEqual(cell.value, value)
        self.assertEqual([e.quote for e in cell.evidence], SEG[7:9])
        self.assertEqual(self.template.export(result.state)['data_rules']['storage_and_management'], value)

    def test_conflicting_repeated_row_still_blocked(self):
        raw = self.blank(); raw['rows'] = [row(self.fields, F[:-1], 'same', {'name': slot('자료 신청', 0), 'included_in_release': slot(True, 9)}),
            row(self.fields, F[:-1], 'same', {'name': slot('자료 신청', 0), 'included_in_release': slot(False, 10)})]
        _, report = self.inspect(raw)
        self.assertTrue(any('duplicate_field_conflict' in issue for issue in report.issues), report.issues)

    def test_identical_repeated_row_uses_existing_dedup_and_evidence(self):
        raw = self.blank(); first = row(self.fields, F[:-1], 'same', {'name': slot('자료 신청', 0)})
        raw['rows'] = [first, deepcopy(first)]
        result, report = self.inspect(raw)
        self.assertFalse(report.issues)
        self.assertEqual(len(self.template.export(result.state)['release_scope']['features']), 1)

    def test_unknown_feature_link_still_rejected(self):
        raw = self.blank(); raw['rows'] = [row(self.fields, S[:-1], 's', {'screen_or_step': slot('신청 화면', 2), 'related_features': slot(['없는 기능'], 2)})]
        _, report = self.inspect(raw)
        self.assertTrue(any('unknown_feature_reference' in issue for issue in report.issues), report.issues)

    def test_mode_append_preserves_existing_window_value_and_evidence(self):
        first = self.blank(); first['sections']['data_rules']['storage_and_management'] = slot(SEG[7], 7)
        initial, report = self.inspect(first); self.assertFalse(report.issues)
        second = self.blank(); second['sections']['data_rules']['storage_and_management'] = slot(SEG[8], 8, mode='append')
        result, report = self.inspect(second, base=initial.state)
        self.assertFalse(report.issues)
        self.assertIn(SEG[7], result.state.cells['data_rules.storage_and_management'].value)
        self.assertIn(SEG[8], result.state.cells['data_rules.storage_and_management'].value)
        self.assertEqual(initial.state.cells['data_rules.storage_and_management'].value, SEG[7])
        self.assertEqual(len(result.state.cells['data_rules.storage_and_management'].evidence), 2)

    def fixture_part(self, part):
        fields, identities = part['fields'], part['identities']
        raw = blank_response(fields, identities)
        if part.get('extraction_part') != 'dependent':
            raw['sections']['overview']['summary'] = slot('자료 신청 및 검토 서비스', 0)
            raw['sections']['overview']['team_members'] = slot(['김개발'], 18)
            raw['sections']['user_problem']['target_users'] = slot('회원과 검토자', 0)
            raw['sections']['policies']['eligibility_and_permissions'] = slot('회원은 다른 회원의 비공개 신청을 볼 수 없다.', 1)
            raw['sections']['policies']['behavior_and_state_changes'] = slot('정상 신청 상태는 검토 대기다.', 17)
            raw['sections']['policies']['open_considerations'] = slot(['연락 방식은 추후 결정한다.'], 13)
            raw['sections']['release_scope']['out_of_scope'] = slot(['통계'], 10)
            raw['rows'] += [row(fields, F[:-1], 'apply', {'name': slot('자료 신청', 0), 'behavior_and_value': slot('회원이 자료를 신청한다.', 0), 'priority': slot('P0', 9), 'included_in_release': slot(True, 9), 'done_criteria': slot(['자료 번호 입력 가능'], 19)}),
                            row(fields, F[:-1], 'approve', {'name': slot('검토 승인', 0), 'behavior_and_value': slot('검토자가 승인한다.', 0), 'priority': slot('P0', 9), 'included_in_release': slot(True, 9)}),
                            row(fields, F[:-1], 'stats', {'name': slot('통계', 10), 'priority': slot('P1', 10), 'included_in_release': slot(False, 10)})]
        if part.get('extraction_part') != 'core':
            raw['sections']['data_rules']['storage_and_management'] = slot(SEG[7]+' '+SEG[8], 7, 8)
            raw['sections']['release_plan']['pre_launch_checks'] = slot(['신청부터 검토 승인까지 정상 흐름 완료'], 11)
            raw['rows'] += [row(fields, S[:-1], 'screen', {'screen_or_step': slot('신청 화면', 2), 'input_fields': slot(['자료 번호'], 2), 'next_screen': slot('확인 화면', 16), 'related_features': slot(['apply'], 0, 2)}),
                            row(fields, E[:-1], 'dup', {'condition': slot('중복 신청', 5), 'system_response': slot('기존 신청번호 안내', 5), 'related_features': slot(['apply'], 0, 5)}),
                            row(fields, E[:-1], 'late', {'condition': slot('신청 마감 후', 6), 'system_response': slot('접수하지 않음', 6), 'user_guidance': slot('마감 사유 안내', 6), 'related_features': slot(['apply'], 0, 6)}),
                            row(fields, D[:-1], 'number', {'name': slot('자료 번호', 3), 'source': slot('회원 직접 입력', 14), 'required': slot(True, 3), 'related_features': slot(['apply'], 0, 2)}),
                            row(fields, D[:-1], 'reviewer', {'name': slot('검토자 이름', 15), 'related_features': slot(['approve'], 0, 15)}),
                            row(fields, D[:-1], 'reason', {'name': slot('철회 사유', 4), 'purpose': slot('철회할 때만 필수 입력', 4)}),
                            row(fields, 'release_plan.milestones', 'schedule', {'stage': slot('출시 일정', 12), 'schedule': slot('3주', 12)})]
        return raw

    def fake_parse(self, calls, parts, *, duplicate_first_dependent=False):
        def parse(**kwargs):
            request = decode_claude_payload(kwargs)
            if 'active_features' in request:
                
                
                
                from extraction.completion_coverage import CompletionInventory, CompletionCoverageReview
                completion_calls = getattr(self, 'completion_calls', [])
                completion_calls.append(request)
                self.completion_calls = completion_calls
                if 'source_conditions' in request:
                    schema = CompletionCoverageReview
                    raw = {'checks': [{'fact_id': f['fact_id'], 'decision': 'not_required',
                        'bindings': [], 'missing_feature_ids': [], 'source_quotes': f['quotes'],
                        'reason': '전송 계약 모의 응답'} for f in request['source_conditions']],
                        'additional_conditions': []}
                else:
                    schema = CompletionInventory
                    raw = {'segments': [{'source_ref': seg['index'], 'facts': [{
                        'claim': seg['text'], 'disposition': 'other', 'feature_ids': [],
                        'quotes': [seg['text']], 'reason': '전송 계약 모의 응답'}]}
                        for seg in request['source_segments']]}
                assert_wire_contract(self, kwargs, schema)
                schema.model_validate(raw)
                return claude_message(json.dumps(raw, ensure_ascii=False))
            calls.append(request)
            part = parts[request.get('extraction_part', 'all')]
            schema = initial_slot_contract(part['fields'], part['identities'])
            self.assertTrue(issubclass(schema, InitialSlotDraft))
            assert_wire_contract(self, kwargs, schema)
            raw = self.fixture_part(part)
            content = json.dumps(raw, ensure_ascii=False)
            if duplicate_first_dependent and request.get('extraction_part') == 'dependent' and len([c for c in calls if c.get('extraction_part')=='dependent']) == 1:
                # SDK가 중복 키를 마지막 값으로 파싱한 상황까지 재현한다.
                content = content.replace('"sections":', '"sections": {}, "sections":', 1)
            schema.model_validate(raw)
            return claude_message(content)
        return parse

    def test_actual_adapter_partitioned_ingestion_and_semantic_review(self):
        parts = {p['extraction_part']:p for p in initial_partitions(self.long_payload)}
        calls, reviews, trace = [], [], []
        model = self.adapter(self.fake_parse(calls, parts))
        # 3단계의 긴 입력 검토는 완전성과 정확성의 두 계약을 사용한다.
        # 이전 최초 추출 fixture의 모든 값 검증은 그대로 유지한다.
        from extraction.structured_contracts import CoverageVerdict, AccuracyVerdict, AuditedCoverage, AuditedFact
        from core.planning_schema import CoverageTarget
        def review(payload):
            reviews.append(payload)
            if payload['review_phase']=='coverage':
                entries=[]
                for seg in payload['source_segments']:
                    targets=[CoverageTarget(path=f['path'], item=f['local_key'])
                             for f in payload['current_draft'] if seg['index'] in f['source_refs']]
                    entries.append(AuditedCoverage(source_ref=seg['index'], facts=[AuditedFact(
                        description=seg['text'], disposition='represented' if targets else 'not_requirement',
                        targets=targets, reason='fixture 근거 연결' if targets else '테스트용 반복 참고 문장', issue_indices=[])]))
                return CoverageVerdict(valid=True, issues=[], coverage=entries)
            self.assertEqual(payload['review_phase'],'accuracy')
            self.assertEqual(payload['missing_issues'],[])
            from extraction.structured_contracts import FieldAudit
            return AccuracyVerdict(valid=True, issues=[], missing_checks=[], field_audit=FieldAudit(
                supported=[f['review_index'] for f in payload['current_draft']], problems=[], uncertain=[]))
        model.structured_review = review
        budget = RecoveryBudget(4); base = ProjectState()
        result = ingest_initial(SimpleNamespace(model=model, template=self.template, fields=self.fields), base,
                                self.long_payload['source_text'], 'fixture.txt', budget=budget,
                                trace=lambda stage, data:trace.append((stage,data)))
        self.assertEqual([c['extraction_part'] for c in calls], ['core', 'dependent'])
        self.assertEqual(len(self.completion_calls), 2)
        self.assertEqual([f['key'] for f in calls[1]['feature_catalog']], ['apply','approve','stats'])
        self.assertTrue(result.source_review_verified); self.assertEqual([r['review_phase'] for r in reviews], ['coverage','accuracy'])
        self.assertEqual(budget.remaining, 4); self.assertEqual(base, ProjectState())
        self.assertTrue(any(stage=='structured_initial_extracted' for stage,_ in trace))
        validate_state(self.template, result.state)
        out = self.template.export(result.state); feats = out['release_scope']['features']
        self.assertEqual([f['priority'] for f in feats], ['P0','P0','P1'])
        self.assertFalse(feats[2]['included_in_release'])
        self.assertEqual(feats[0]['done_criteria'], ['자료 번호 입력 가능'])
        self.assertEqual(out['release_plan']['pre_launch_checks'], ['신청부터 검토 승인까지 정상 흐름 완료'])
        self.assertEqual(out['overview']['team_members'], ['김개발'])
        self.assertEqual(out['policies']['open_considerations'], ['연락 방식은 추후 결정한다.'])
        self.assertIn('다른 회원의 비공개 신청을 볼 수 없다', out['policies']['eligibility_and_permissions'])
        self.assertEqual(out['user_experience']['screens'][0]['next_screen'], '확인 화면')
        self.assertEqual(out['user_experience']['screens'][0]['related_features'], [feats[0]['id']])
        self.assertEqual([e['condition'] for e in out['policies']['exceptions']], ['중복 신청', '신청 마감 후'])
        self.assertEqual([d['source'] for d in out['data_rules']['fields']], ['회원 직접 입력', None, None])
        self.assertIsNone(out['data_rules']['fields'][2]['required'])
        self.assertIn('철회할 때만', out['data_rules']['fields'][2]['purpose'])
        self.assertEqual(out['release_plan']['milestones'][0]['schedule'], '3주')

    def test_short_actual_adapter_keeps_single_call(self):
        payload = dict(self.payload, source_text=TEXT)
        parts = {p['extraction_part']:p for p in initial_partitions(payload)}
        self.assertEqual(list(parts), ['all'])
        calls = []; budget = RecoveryBudget(4)
        model = self.adapter(self.fake_parse(calls, parts))
        draft = extract_initial_window(model, payload, budget, None)
        self.assertEqual(len(calls), 1); self.assertEqual(budget.remaining, 4)
        self.assertTrue(any(f.path == S+'related_features' for f in draft.fields))

    def test_raw_duplicate_key_retry_only_failed_part(self):
        parts = {p['extraction_part']:p for p in initial_partitions(self.long_payload)}
        calls = []; budget = RecoveryBudget(4)
        model = self.adapter(self.fake_parse(calls, parts, duplicate_first_dependent=True))
        draft = extract_initial_window(model, self.long_payload, budget, None)
        self.assertEqual([c['extraction_part'] for c in calls], ['core','dependent','dependent'])
        self.assertEqual(budget.remaining, 3)
        self.assertIn('duplicate_initial_json_key:sections', calls[2]['recovery_feedback']['issues'])
        self.assertEqual(calls[1]['feature_catalog'], calls[2]['feature_catalog'])
        self.assertTrue(draft.fields)

    def test_adapter_converts_invalid_number_to_existing_model_error(self):
        def parse(**kwargs):
            schema = self.schema; assert_wire_contract(self, kwargs, schema)
            raw = self.blank(); raw['sections']['overview']['summary'] = slot('자료', -1)
            schema.model_validate(raw)
            return claude_message(json.dumps(raw, ensure_ascii=False))
        with self.assertRaises(ModelError) as error: self.adapter(parse).structured_extract(self.payload)
        self.assertEqual(error.exception.kind, 'candidate_validation')
        self.assertIn('invalid_initial_source_ref', error.exception.issues[0])

    def test_existing_structural_and_semantic_patch_contract_unchanged(self):
        def parse(**kwargs):
            req = decode_claude_payload(kwargs)
            _, schema = typed_contract(self.fields, IDENTITIES, indexed=req['repair_kind'] == 'semantic')
            self.assertFalse(issubclass(schema, InitialSlotDraft)); assert_wire_contract(self, kwargs, schema)
            raw = {'remove': [], 'upsert': {'sections': [{'section': 'overview', 'facts': [{'field':'summary','value':'신청과 검토','quotes':[SEG[0]],'mode':'set'}]}], 'rows': []}}
            schema.model_validate(raw)
            return claude_message(json.dumps(raw, ensure_ascii=False))
        model = self.adapter(parse)
        for kind in ('structure','semantic'):
            request = dict(self.payload, previous_draft=StructuredDraft(fields=[]).model_dump(), repair_kind=kind)
            patch_result = model.structured_correct(request)
            self.assertEqual(patch_result.upsert[0].value, '신청과 검토')
        self.assertNotIn('고정 슬롯', CORRECT_PROMPT)
        self.assertNotIn('고정 슬롯', STRUCTURAL_CORRECT_PROMPT)

    def test_input_and_parsed_response_not_mutated(self):
        raw = self.blank(); raw['sections']['overview']['summary'] = slot('자료', 0)
        obj = self.schema.model_validate(raw); before = obj.model_dump(by_alias=True)
        self.assertEqual(to_initial_slot_draft(obj, source_text=TEXT), to_initial_slot_draft(obj, source_text=TEXT))
        self.assertEqual(obj.model_dump(by_alias=True), before)
        self.assertEqual(raw['sections']['overview']['summary']['source_refs'], [0])

    def test_domain_neutral_targeted_guidance_present_in_actual_schema(self):
        schema = self.schema.model_json_schema()['$defs']
        for path, expected in INITIAL_FIELD_GUIDANCE.items():
            group, _, leaf = path.rpartition('.')
            with self.subTest(path=path):
                self.assertEqual(schema['InitialSlots_'+group.replace('.', '_')]['properties'][leaf]['description'], expected)
        for text in ('독립 출시 범위', '금지 동작', '개별 필드별', 'source_refs', '필드별 슬롯', '미정·보류', '실제 입력 주체', '별도 행', '전용 필드'):
            self.assertIn(text, EXTRACT_PROMPT)
        self.assertNotIn('EquipFlow', EXTRACT_PROMPT)
        self.assertNotIn('장비 관리자', EXTRACT_PROMPT)


if __name__ == '__main__':
    unittest.main()
