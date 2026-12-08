"""Conservative Responses API structured-output adapter.

Strict native output requires a closed object and all of its keys required.
Small nested optional objects can be represented exactly by a union of closed
objects. Larger or root-level optional objects use the full original schema
in JSON-object mode. No optional value is silently changed to null or required.
The completion review has a separately audited wire-only explicit empty list
requirement; the original business model and local parsing remain unchanged.
"""
from dataclasses import dataclass
from itertools import combinations
import json

from providers.common.transport import compact_schema


@dataclass(frozen=True)
class SchemaPlan:
    original: dict
    native: dict | None
    reason: str

    @property
    def mode(self):
        return 'native_json_schema' if self.native is not None else 'schema_guided_json'


class UnsupportedSchema(ValueError):
    pass


def schema_json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


_SUPPORTED = frozenset({'type', 'properties', 'required', 'additionalProperties',
    '$defs', '$ref', 'anyOf', 'items', 'enum', 'const', 'description',
    'title', 'default', 'minimum', 'maximum', 'exclusiveMinimum',
    'exclusiveMaximum', 'multipleOf', 'minItems', 'maxItems', 'pattern', 'format'})
_TYPES = frozenset({'object', 'array', 'string', 'integer', 'number', 'boolean', 'null'})
_FORMATS = frozenset({'date-time', 'time', 'date', 'duration', 'email', 'hostname', 'ipv4', 'ipv6', 'uuid'})
# Local conservative limits, not advertised service limits.
_MAX_BYTES = 65536
_MAX_NODES = 6000
_MAX_OBJECT_DEPTH = 10
_MAX_PROPERTIES = 5000
_MAX_OPTIONALS = 2


def _convert(node, *, root=False):
    if not isinstance(node, dict) or set(node) - _SUPPORTED:
        raise UnsupportedSchema('unsupported_schema_keyword')
    out = {}
    for key, value in node.items():
        if key in ('title', 'default'):
            # The original local parser still owns defaults and omission semantics.
            continue
        if key == '$defs':
            if not root or not isinstance(value, dict):
                raise UnsupportedSchema('nested_definitions')
            out[key] = {name: _convert(child) for name, child in value.items()}
        elif key == 'properties':
            if not isinstance(value, dict):
                raise UnsupportedSchema('invalid_properties')
            out[key] = {name: _convert(child) for name, child in value.items()}
        elif key == 'anyOf':
            if not isinstance(value, list) or not value or len(value) > 32 or root:
                raise UnsupportedSchema('unsupported_union')
            out[key] = [_convert(child) for child in value]
        elif key == 'items':
            out[key] = _convert(value)
        elif key == 'additionalProperties':
            if value is not False:
                raise UnsupportedSchema('open_object')
            out[key] = False
        elif key == 'const':
            if 'enum' in node or type(value) not in (str, int, float, bool):
                raise UnsupportedSchema('unsupported_const')
            out['enum'] = [value]
        elif key == 'enum':
            if not isinstance(value, list) or not value or any(type(v) not in (str, int, float, bool) for v in value):
                raise UnsupportedSchema('unsupported_enum')
            out[key] = value
        elif key == 'type':
            if not isinstance(value, str) or value not in _TYPES:
                raise UnsupportedSchema('unsupported_type')
            out[key] = value
        elif key == 'format':
            if value not in _FORMATS:
                raise UnsupportedSchema('unsupported_format')
            out[key] = value
        else:
            out[key] = value
    if '$ref' in out:
        # Avoid unsupported reference siblings, while preserving field guidance.
        if set(out) == {'$ref', 'description'}:
            return {'anyOf': [{'$ref': out['$ref']}], 'description': out['description']}
        if set(out) != {'$ref'}:
            raise UnsupportedSchema('reference_siblings')
        return out
    if 'type' not in out and 'anyOf' not in out:
        raise UnsupportedSchema('untyped_schema')
    if out.get('type') == 'object':
        props = out.get('properties')
        if not isinstance(props, dict) or out.get('additionalProperties') is not False:
            raise UnsupportedSchema('open_object')
        required = out.get('required', [])
        if not isinstance(required, list) or any(not isinstance(k, str) or k not in props for k in required) or len(set(required)) != len(required):
            raise UnsupportedSchema('invalid_required')
        optional = [key for key in props if key not in required]
        if optional:
            if root or len(optional) > _MAX_OPTIONALS or set(out) - {'type','properties','required','additionalProperties','description'}:
                raise UnsupportedSchema('optional_presence_preserved_by_guided_mode')
            # Each branch has exactly its original set of present properties.
            # This preserves omitted vs null vs empty, and model_fields_set.
            variants = []
            for count in range(len(optional) + 1):
                for subset in combinations(optional, count):
                    selected = {k: v for k, v in props.items() if k in required or k in subset}
                    variants.append({'type': 'object', 'properties': selected,
                        'required': list(selected), 'additionalProperties': False})
            result = {'anyOf': variants}
            if 'description' in out:
                result['description'] = out['description']
            return result
        out['required'] = list(props)
    elif 'properties' in out or 'required' in out or 'additionalProperties' in out:
        raise UnsupportedSchema('object_constraints_without_object')
    if out.get('type') == 'array' and 'items' not in out:
        raise UnsupportedSchema('untyped_array')
    if root and out.get('type') != 'object':
        raise UnsupportedSchema('non_object_root')
    return out


def _check_graph(root):
    defs = root.get('$defs', {})
    refs = {'#/$defs/' + k.replace('~', '~0').replace('/', '~1'): v for k, v in defs.items()}
    nodes = 0
    properties = 0

    def walk(node, depth, ancestors):
        nonlocal nodes, properties
        nodes += 1
        if nodes > _MAX_NODES:
            raise UnsupportedSchema('schema_graph_limit')
        if '$ref' in node:
            ref = node['$ref']
            if not isinstance(ref, str) or ref not in refs or ref in ancestors:
                raise UnsupportedSchema('unsupported_reference')
            walk(refs[ref], depth, ancestors | {ref})
            return
        if node.get('type') in ('object', 'array'):
            depth += 1
            if depth > _MAX_OBJECT_DEPTH:
                raise UnsupportedSchema('schema_depth_limit')
        properties += len(node.get('properties', {}))
        if properties > _MAX_PROPERTIES:
            raise UnsupportedSchema('schema_property_limit')
        for child in node.get('properties', {}).values():
            walk(child, depth, ancestors)
        for child in node.get('anyOf', []):
            walk(child, depth, ancestors)
        if 'items' in node:
            walk(node['items'], depth, ancestors)
    walk(root, 0, set())
    # Also inspect unused definitions; the server compiles the whole schema.
    for key, child in refs.items():
        walk(child, 0, {key})


def prepare_schema(schema, mode='auto'):
    original = compact_schema(schema)
    if mode == 'guided':
        return SchemaPlan(original, None, 'configured_guided')
    try:
        native = _convert(original, root=True)
        _check_graph(native)
        if len(schema_json(native).encode('utf-8')) > _MAX_BYTES:
            raise UnsupportedSchema('schema_size_limit')
        return SchemaPlan(original, native, 'supported_strict_subset')
    except UnsupportedSchema as exc:
        return SchemaPlan(original, None, str(exc))


def _issue_audit_plan(schema, payload, mode):
    """Constrain only a rule the common assessment validator already enforces.

    Native branches are disjoint by issue_id and decision. An unsupported
    server schema still falls back to the original Pydantic schema and guided
    instructions; no local business rule or parser is relaxed.
    """
    from copy import deepcopy
    from providers.gpt.contract_guidance import eligible_evidence_ids
    issues = payload.get('proposed_issues')
    eligible = eligible_evidence_ids(issues)
    if not issues or eligible is None:
        return None
    ids = [i['issue_id'] for i in issues]
    other = [iid for iid in ids if iid not in eligible]
    wire = deepcopy(schema)
    assessment = wire.get('$defs', {}).get('IssueAssessment', {})
    props = assessment.get('properties', {})
    decisions = ['confirmed', 'rejected', 'uncertain']
    if (assessment.get('type') != 'object' or props.get('decision', {}).get('enum') != decisions
            or props.get('issue_id', {}).get('type') != 'string'
            or props.get('current_evidence', {}).get('type') != 'array'
            or set(props) - set(assessment.get('required', [])) != {'current_evidence'}
            or wire.get('properties', {}).get('assessments', {}).get('items') != {'$ref': '#/$defs/IssueAssessment'}):
        return None
    variants = []
    for group, allowed, evidence_allowed in ((eligible, ['confirmed'], True),
            (eligible, ['rejected', 'uncertain'], False), (other, decisions, False)):
        if not group:
            continue
        branch = deepcopy(assessment)
        p = branch['properties']
        p['issue_id']['enum'] = group
        p['decision']['enum'] = allowed
        branch['required'] = list(p)
        if not evidence_allowed:
            p['current_evidence']['maxItems'] = 0
        variants.append(branch)
    wire['$defs']['IssueAssessment'] = {'anyOf': variants}
    plan = prepare_schema(wire, mode)
    if plan.native is None:
        return None
    return SchemaPlan(compact_schema(schema), plan.native, 'issue_audit_current_evidence_scope')


def _accuracy_plan(schema, payload, mode):
    """Expose the existing accuracy validator's exact missing-check and field scope.

    Only the wire schema is narrowed. Keep the original common parser and all
    local validators. Native mode requires the audit object only when the
    current request already requires it; otherwise keep optional presence.
    """
    from copy import deepcopy
    from providers.gpt.contract_guidance import final_accuracy_missing_ids, receipt_issue_ids
    ids = final_accuracy_missing_ids(payload)
    fields = payload.get('current_draft') if isinstance(payload, dict) else None
    indexed = (isinstance(fields, list) and bool(fields) and all(
        isinstance(f, dict) and type(f.get('review_index')) is int and f['review_index'] == n
        for n, f in enumerate(fields)))
    if (ids is None and indexed and payload.get('review_phase') == 'accuracy'
            and payload.get('verification_kind') == 'initial'
            and payload.get('field_audit_required') is True):
        ids = receipt_issue_ids(payload.get('missing_issues'))
    if ids is None:
        return None
    props = schema.get('properties', {})
    checks = props.get('missing_checks', {})
    defs = schema.get('$defs', {})
    iid = defs.get('MissingCheck', {}).get('properties', {}).get('issue_id', {})
    if (set(props) != {'valid', 'issues', 'missing_checks', 'field_audit'}
            or set(schema.get('required', [])) != {'valid', 'issues', 'missing_checks'}
            or checks.get('type') != 'array'
            or checks.get('items') != {'$ref': '#/$defs/MissingCheck'}
            or iid.get('type') != 'string'):
        return None
    wire = deepcopy(schema)
    if not _scope_issue_receipts(wire, 'missing_checks', 'MissingCheck', ids):
        return None
    if payload.get('field_audit_required') is True:
        audit = wire['properties']['field_audit']
        if audit.get('anyOf') != [{'$ref': '#/$defs/FieldAudit'}, {'type': 'null'}]:
            return None
        # field_audit_errors already rejects null or absent in this case.
        wire['properties']['field_audit'] = {'$ref': '#/$defs/FieldAudit'}
        wire['required'].append('field_audit')
        if indexed:
            # Mirror the existing local index validator, not a new semantic rule.
            # Missing or duplicate indices still fail the original full audit.
            defs = wire['$defs']
            indices = [defs['FieldAudit']['properties']['supported']['items'],
                       defs['FieldProblemReceipt']['properties']['field_index'],
                       defs['FieldUncertainty']['properties']['field_index']]
            for index in indices:
                index.update(minimum=0, maximum=len(fields)-1)
    plan = prepare_schema(wire, mode)
    reason = ('final_accuracy_missing_scope' if payload.get('verification_kind') == 'final'
              else 'initial_accuracy_field_scope')
    return SchemaPlan(plan.original, plan.native, reason if plan.native is not None else plan.reason)


def _scope_issue_receipts(wire, field, definition, ids):
    """Mirror a common validator's exact receipt count and allowed ID scope.

    JSON Schema cannot guarantee distinct object IDs; the common validator still
    checks uniqueness, evidence, status, and every actual change.
    """
    checks = wire.get('properties', {}).get(field, {})
    iid = wire.get('$defs', {}).get(definition, {}).get('properties', {}).get('issue_id', {})
    if (checks.get('type') != 'array' or checks.get('items') != {'$ref': '#/$defs/' + definition}
            or iid.get('type') != 'string'):
        return False
    checks['minItems'] = checks['maxItems'] = len(ids)
    if ids:
        iid['enum'] = ids
    return True


def _recheck_plan(schema, payload, mode):
    from copy import deepcopy
    from providers.gpt.contract_guidance import receipt_issue_ids
    if not isinstance(payload, dict) or payload.get('review_phase') != 'recheck':
        return None
    ids = receipt_issue_ids(payload.get('previous_issues'))
    if ids is None:
        return None
    wire = deepcopy(schema)
    if not _scope_issue_receipts(wire, 'issue_checks', 'PriorIssueCheck', ids):
        return None
    plan = prepare_schema(wire, mode)
    return SchemaPlan(plan.original, plan.native, 'recheck_issue_scope' if plan.native is not None else plan.reason)


def prepare_contract_schema(contract, mode='auto', *, payload=None):
    """Apply narrowly scoped GPT wire constraints for existing contracts.

    The common model deliberately defaults that list to empty; no business code
    distinguishes its absence from an empty list. Other optional fields retain
    their original presence semantics. The original local parser is unchanged.
    """
    schema = contract.model_json_schema()
    if contract.__name__ == 'RecheckVerdict':
        from extraction.structured_contracts import RecheckVerdict
        if contract is RecheckVerdict:
            scoped = _recheck_plan(schema, payload, mode)
            if scoped is not None:
                return scoped
    if contract.__name__ == 'AccuracyVerdict':
        from extraction.structured_contracts import AccuracyVerdict
        if contract is AccuracyVerdict:
            scoped = _accuracy_plan(schema, payload, mode)
            if scoped is not None:
                return scoped
    if (mode == 'auto' and contract.__name__ == 'IssueAuditVerdict'
            and isinstance(payload, dict) and payload.get('review_phase') == 'adjudicate'):
        from extraction.structured_contracts import IssueAuditVerdict
        if contract is IssueAuditVerdict:
            scoped = _issue_audit_plan(schema, payload, mode)
            if scoped is not None:
                return scoped
    if mode != 'auto' or contract.__name__ != 'CompletionCoverageReview':
        return prepare_schema(schema, mode)
    from extraction.completion_coverage import CompletionCoverageReview
    if contract is not CompletionCoverageReview:
        return prepare_schema(schema, mode)
    if set(schema.get('properties', {})) != {'checks', 'additional_conditions'} or set(schema.get('required', [])) != {'checks'}:
        return prepare_schema(schema, mode)
    from copy import deepcopy
    wire = deepcopy(schema)
    wire['required'] = list(wire['properties'])
    plan = prepare_schema(wire, mode)
    if plan.native is None:
        return prepare_schema(schema, mode)
    return SchemaPlan(compact_schema(schema), plan.native, 'completion_explicit_supplemental_list')
