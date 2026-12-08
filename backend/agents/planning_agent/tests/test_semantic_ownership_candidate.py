"""Offline recorded FINAL01 checks for the experimental ownership refactor."""
import json
from pathlib import Path
from collections import defaultdict
import pytest
from core.model_runtime import RecoveryBudget, ModelError
from core.planning_logic import Source
from core.planning_schema import Template, ProjectState, IDENTITIES
from extraction.structured_candidate import inspect_candidate, apply_patch
from extraction.structured_contracts import StructuredDraft, StructuredPatch, StructuredVerdict, RecheckVerdict, issue_records
from extraction.completion_coverage import CompletionInventory, CompletionCoverageReview
from extraction.semantic_reviewer import SemanticReviewer, completion_recheck_disputes, recheck_change_scope
from extraction.semantic_correction import actual_changes, exact_list_changes
from providers.gpt.schema_adapter import prepare_contract_schema

ROOT = Path(__file__).resolve().parents[1]

@pytest.fixture(scope='module')
def recorded():
    f=json.loads((ROOT/'tests/fixtures/gpt_final01_classification_replay.json').read_text(encoding='utf-8'))
    source=Source(f['source']); assert source.digest==f['source_sha256']
    t=Template(ROOT/'templates/planning-template.json'); base=ProjectState()
    before, r=inspect_candidate(t,base,StructuredDraft.model_validate(f['initial']),source,0,len(source.text)); assert not r.issues
    draft=r.normalized
    after,r=inspect_candidate(t,base,apply_patch(draft,StructuredPatch.model_validate(f['first_patch'])),source,0,len(source.text)); assert not r.issues
    changes=actual_changes(draft,r.normalized); assert changes==f['changes']
    groups=defaultdict(list)
    for fact in f['completion']['facts']:
        if fact['fact_id'].startswith('S'):
            groups[fact['source_ref']].append({k:v for k,v in fact.items() if k not in ('source_ref','fact_id')})
    inventory=CompletionInventory(segments=[{'source_ref':ref,'facts':fs} for ref,fs in sorted(groups.items())])
    receipt=CompletionCoverageReview.model_validate(f['completion']['review'])
    class Replay:
        supports_completion_coverage=True
        supports_scoped_semantic_review=True
        supports_field_semantic_audit=True
        def completion_inventory(self,payload): return inventory.model_copy(deep=True)
        def review_completion_coverage(self,payload): return receipt.model_copy(deep=True)
    reviewer=SemanticReviewer(Replay(),t,t.fields,source.text,0,{'previous_context':'','identities':IDENTITIES},RecoveryBudget(0),None)
    prior=reviewer.audit_completion(StructuredVerdict(valid=True,issues=[]),before,draft)
    return f, source,t,before,draft,after,r.normalized,changes,reviewer,prior

def test_recorded_classification_disputes(recorded):
    f,source,t,before,draft,after,new,changes,reviewer,prior=recorded
    raw=RecheckVerdict.model_validate(f['recheck'])
    disputes=completion_recheck_disputes(raw,prior.issues,changes,source.text,t,new,after.state,previous_draft=draft,previous_state=before.state)
    assert set(disputes)=={'SI-d0715adba90fcda9','SI-3370f96385af97e0'}
    scopes=recheck_change_scope(prior.issues,changes,t,draft,new)
    assert all(row.get('completion_audit') for row in scopes if row['issue_id'] in disputes)
    with pytest.raises(ModelError) as err:
        reviewer._reconcile_completion_disputes(disputes,after,before.state)
    assert 'completion_recheck_disagreement' in err.value.issues

def test_recorded_id_scope(recorded):
    jsonschema=pytest.importorskip('jsonschema')
    f,*_=recorded
    ids=[c['issue_id'] for c in f['recheck']['issue_checks']]
    plan=prepare_contract_schema(RecheckVerdict,'guided',payload={'review_phase':'recheck','previous_issues':[{'issue_id':i} for i in ids]})
    schema=plan.original
    jsonschema.Draft202012Validator.check_schema(schema)
    validator=jsonschema.Draft202012Validator(schema)
    assert not list(validator.iter_errors(f['recheck']))
    assert any('issue_id' in list(e.path) for e in validator.iter_errors(f['second_recheck']))

def test_exact_changes_preserve_duplicates():
    path='release_scope.features.done_criteria'; key='FEAT-001'
    change={'path':path,'local_key':key,'before':{'path':path,'local_key':key,'value':['a','a','b']},'after':{'path':path,'local_key':key,'value':['b','a','c']}}
    assert exact_list_changes([change])==[{'change_index':0,'path':path,'local_key':key,'preserved_pairs':[[0,1],[2,0]],'removed_before_indices':[1],'added_after_indices':[2]}]
