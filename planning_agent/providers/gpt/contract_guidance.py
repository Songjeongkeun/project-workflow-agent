"""GPT wire guidance for existing semantic contracts, without new decisions.

Only literal list differences and the existing current_evidence eligibility
rule are projected. No response, permission, business policy or verdict is
rewritten here. All common validators still run on the original payload.
"""
from extraction.semantic_correction import exact_list_changes
from core.requirement_semantics import COMPLETION_SCOPE_RULE

# GPT-only clarification; preserve the original shared Claude/Gemini prompt text.
_COMPLETION_DEFINITION_BOUNDARY = '데이터 사전의 필수 여부·자료형·허용 값 집합·출처·관계는 그 자체로 관련된 모든 기능의 완료 기준이 아니다. 원문이 해당 기능의 입력 성공·거절, 실제 저장값·상태 전이, 표시 또는 변경 차단을 직접 요구한 경우에는 그 기능의 검증 가능한 조건으로 보존한다. 화면 구성도 단순 화면/항목 정의와 특정 기능에 직접 귀속된 표시·입력·사용자 행동·화면 이동의 검증 조건을 구별한다. 다른 필드에 있다는 이유만으로 직접 귀속된 조건을 제외하지 않고, 관련 기능 목록만으로 모든 정의를 완료 기준으로 복제하지 않는다.'

_COMPLETION_PATH = 'release_scope.features.done_criteria'

# The former final-only relation rule is a single business policy for the
# existing initial/final reviews, independent adjudication and correction.
# Stage-specific receipt rules remain separate; no verdict or evidence changes.
_RELATION_POLICY = (
    '데이터 related_features는 원문의 데이터별 명시 관계를 우선 보존한다. 해당 행의 기존 원문 번호·인용을 먼저 확인한다. '
    '동일 화면에 표시된 데이터와 그 화면의 related_features를 기계적으로 교차 연결하지 않는다. '
    '공유 화면의 표시 항목이나 이동 대상이라는 이유만으로 그 화면의 다른 동작까지 직접 데이터를 사용한다고 볼 수 없다. '
    '원문이 직접 명시하거나 필연적으로 뒷받침하는 기능별 데이터 사용 근거가 별도로 있을 때 '
    '기존 명시 관계의 제한과 모순되지 않는 실제 누락만 기존 relation 계약으로 보고한다. '
    '명시된 관계를 추론으로 확대·축소하지 않는다. 직접 근거가 서로 충돌하면 임의로 확정하지 않는다. '
    '앞선 오류 판정이나 교정 요청 자체는 새로운 원문 근거가 아니다. '
    '기존에 명시된 관계, 잘못된 연결, 실제 누락 및 근거가 불충분한 경우에 대한 검토 기준은 유지한다. '
    '각 단계의 기존 검토 범위와 판정·교정 권한은 그대로 유지한다.'
)

_REVIEW = ('현재 검토 단계의 목적을 구분하고 원문과 실제 저장값을 대조한다. '
           '번호·ID·경로는 현재 계약에 있는 값만 사용한다. '
           '독립 사실의 부재와 분류 부족을 구분한다. 근거 부족은 기존 불확실 판정으로 남긴다.\n'
           + _RELATION_POLICY)
_PATCH = ('upsert.sections와 upsert.rows는 배열이며 각 facts도 배열이다. '
          '동일 section/collection+key의 동일 field는 응답 전체에서 최대 한 번 반환한다. '
          '여러 오류가 같은 필드를 가리키면 모든 허용 교정 내용을 하나의 fact에 합치고 근거 번호를 함께 반환한다. '
          '기존 완료 기준에 누락 조건만 추가하는 경우 mode=append와 추가분만 반환한다. '
          '실제로 잘못된 기존 조건을 교체할 때만 set으로 전체 수정값을 반환하고 정상 조건·근거를 빠짐없이 유지한다. '
          'related_features는 기존 set 및 관계 병합 계약을 따른다. 권한 밖의 필드는 반환하지 않는다. '
          '출력 직전 (group,key,field)의 중복, remove와 upsert의 충돌, 기존 조건 보존을 확인한다.')
_TARGET_BINDING = ('repair_targets의 각 (path, local_key, action)은 정확한 교정 권한이다. '
                   '반복 행의 collection은 path의 마지막 점 앞까지, field는 마지막 이름, key는 해당 local_key를 그대로 사용한다. '
                   '다른 행의 이름이나 앞 행의 key를 복사하지 않는다. candidate_rows의 public_id/internal_id는 읽기 참조이며 응답 key로 대체하지 않는다. '
                   '같은 field라도 local_key가 다르면 별도 행이다. 서로 다른 행의 값이나 근거를 한 행에 합치지 않는다. '
                   '단일 필드는 section에 기록한다. remove의 group과 key도 동일한 대상에 대응해야 한다.')
_ASSESS = ('gpt_current_evidence_eligible_issue_ids는 기존 계약상 current_evidence를 사용할 수 있는 오류 ID 목록이다. '
           '목록에 포함되고 decision=confirmed인 경우에만 current_evidence에 실제 완료 기준의 정확한 값을 기록한다. '
           '그 외에는 반드시 current_evidence=[]로 두고 current_claim 및 locations 규칙을 따른다. '
           '이 목록은 오류를 확인하라는 지시가 아니며 원문 근거와 독립 판단은 그대로 필요하다.')
_RECHECK = ('실제 적용 결과는 previous_changes.after 및 candidate_json이다. '
            '교정 요청의 추가분, previous_issues, 이전 coverage 기록을 변경 후 전체 값으로 해석하지 않는다. '
            'exact_list_changes(기존 직접 호출에서는 gpt_exact_list_changes)는 previous_changes의 before.value와 after.value를 Python이 문자열 완전 일치로 비교한 읽기 전용 자료다. '
            '모든 번호는 0부터 시작하며 preserved_pairs의 [이전,이후] 위치는 같은 원소를 뜻한다. '
            '삭제 여부를 판단하기 전에 해당 after.value의 실제 위치를 확인한다. '
            'preserved_pairs에 있는 원소를 삭제되었다고 보고하지 않는다. '
            'removed_before_indices가 비어 있으면 기존 목록 원소의 문자 그대로의 삭제는 없다. '
            '이 자료는 의미적 정확성, 분류 적합성 또는 새 조건의 근거를 승인하지 않는다. '
            '추가 조건의 오류·모순, 실제 삭제 및 변경의 의미는 원문과 전체 후보를 독립 검토한다.')


_FINAL_ACCURACY = ('정확성 검토에서 missing_checks의 유일한 대상은 이번 coverage의 missing_issues이다. '
                   'previous_issues는 이전 검토 이력이고 previous_changes는 교정 이력이다. '
                   '이전 오류 ID는 현재 missing_issues에도 동일한 ID가 있는 경우에만 missing_checks에 기록한다. '
                   'missing_issues가 []이면 반드시 missing_checks=[]를 반환한다. '
                   '새로 발견한 실제 누락·분류·관계·회귀 오류는 기존 issues 계약에 기록하고 전체 정확성 및 field_audit 검토를 계속한다. '
                   '이전 오류를 누락 목록으로 복사하거나 단순히 이전 판정만으로 현재 후보를 승인하지 않는다.')


def receipt_issue_ids(issues):
    """Exact input scope; malformed and duplicate IDs are never guessed."""
    if not isinstance(issues, list):
        return None
    ids = []
    for issue in issues:
        if not isinstance(issue, dict) or not isinstance(issue.get('issue_id'), str):
            return None
        iid = issue['issue_id']
        if not iid or not iid.strip() or iid in ids:
            return None
        ids.append(iid)
    return ids


def final_accuracy_missing_ids(payload):
    """Exact current coverage IDs; previous review history grants no response scope."""
    if (not isinstance(payload, dict) or payload.get('review_phase') != 'accuracy'
            or payload.get('verification_kind') != 'final'):
        return None
    return receipt_issue_ids(payload.get('missing_issues'))


def eligible_evidence_ids(issues):
    if receipt_issue_ids(issues) is None:
        return None
    eligible = []
    for issue in issues:
        targets = issue.get('targets')
        if (issue.get('kind') == 'classification' and isinstance(targets, list) and targets
                and all(isinstance(t, dict) and t.get('path') == _COMPLETION_PATH
                        and t.get('action') == 'upsert' for t in targets)):
            eligible.append(issue['issue_id'])
    return eligible



def guide_request(payload, task, contract, *, review):
    """Return a wire-only projection; original payload and task are untouched."""
    if COMPLETION_SCOPE_RULE in task and _COMPLETION_DEFINITION_BOUNDARY not in task:
        task += "\n" + _COMPLETION_DEFINITION_BOUNDARY
    if not review and contract == 'InitialTypedPatch' and payload.get('repair_kind') == 'semantic':
        return payload, task + '\n' + _PATCH + '\n' + _RELATION_POLICY + '\n' + _TARGET_BINDING
    if not review and contract == 'AdvisoryDraft' and 'data_rules.' in payload.get('proposal_policy', {}).get('optional_patch_prefixes', []):
        return payload, task + ('\ndata_rules.fields.required=true는 항상 필수라는 뜻이다. 특정 동작·상태에서만 '
                                '필수인 항목은 required=true로 제안하지 않는다. 기존 문서에 조건이 이미 적혀 있다면 '
                                '그 조건을 새 제안으로 반복하지 않는다. 추가 후보가 없으면 patches=[]를 반환한다.')
    if not review and contract == 'TurnPlan' and any(
            word in (payload.get('source_text') or '') for word in ('삭제', '지워', '비워', '제거')):
        task += ('\n기존 행에서 사용자가 정의·설명 등 특정 필드만 지우라고 하면 그 필드에 clear를 사용하고 '
                 '행의 이름과 나머지 값은 유지한다. 예를 들어 용어 정의만 삭제하면 '
                 'release_plan.glossary_and_references.definition에 clear를 사용한다. '
                 '행 전체를 삭제하라는 명시적 요청에는 remove_item을 사용한다.')
    if not review:
        return payload, task
    if contract == 'IssueAuditVerdict' and payload.get('review_phase') == 'adjudicate':
        ids = eligible_evidence_ids(payload.get('proposed_issues'))
        if ids is not None and 'gpt_current_evidence_eligible_issue_ids' not in payload:
            return dict(payload, gpt_current_evidence_eligible_issue_ids=ids), task + '\n' + _REVIEW + '\n' + _ASSESS
    if contract == 'RecheckVerdict' and payload.get('review_phase') == 'recheck':
        changes = payload.get('exact_list_changes')
        if changes:
            return payload, task + '\n' + _REVIEW + '\n' + _RECHECK
        changes = exact_list_changes(payload.get('previous_changes'))
        if changes and 'gpt_exact_list_changes' not in payload:
            return dict(payload, gpt_exact_list_changes=changes), task + '\n' + _REVIEW + '\n' + _RECHECK
    if contract == 'AccuracyVerdict' and payload.get('review_phase') == 'accuracy' and payload.get('retry_field_indices'):
        # The ordinary instruction requires every index. Only an exact missing
        # receipt retry on the same candidate may return a partial audit.
        scope = ('이번 호출은 이전 정확성 판정의 누락 번호 복구다. retry_field_indices의 번호만 field_audit에 반환한다. '
                 'issues는 해당 필드의 새 오류만 기록하고 issue_indices는 이번 응답의 0 기반 번호다. '
                 '기존 missing_checks는 Python이 보존하므로 []로 둔다. 다른 실제 오류 또는 기존 판정 변경이 필요하면 '
                 '부분 응답 대신 모든 필드와 missing_checks를 포함한 전체 정확성 검토를 반환한다. '
                 '전체 원문과 후보 문맥은 계속 검토하며 근거 없는 정상 판정을 만들지 않는다.')
        return payload, task + '\n' + _REVIEW + '\n' + scope
    if contract == 'AccuracyVerdict' and final_accuracy_missing_ids(payload) is not None:
        return payload, task + '\n' + _REVIEW + '\n' + _FINAL_ACCURACY
    if contract in ('CoverageReadResponse', 'CoverageVerdict', 'AccuracyVerdict', 'IssueAuditVerdict', 'RecheckVerdict'):
        return payload, task + '\n' + _REVIEW
    return payload, task
