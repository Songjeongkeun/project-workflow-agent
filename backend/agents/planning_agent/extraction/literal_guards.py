# 원문의 명시적 값이 교정에서 변경되거나 누락됐는지 검사한다.
import re
from collections import defaultdict
from core.planning_logic import review_segments
from core.planning_schema import SYSTEM_OWNED_PATHS
from extraction.semantic_references import literal

# 동일 문구에서 숫자/부정만 바뀐 경우만 명백한 변형으로 판단한다.
# 일반적인 문장 유사도나 형태소 추정으로 내용을 삭제하거나 교정하지 않는다.
_NUM = re.compile(r'\d+(?:[.,]\d+)*')

_NEG_PAIRS = (('할수없다','할수있다'), ('할수없어','할수있어'), ('하지않는다','한다'), ('하지않아','해'),
              ('cannot','can'), ('mustnot','must'), ('isnotallowed','isallowed'))


# 직접 인용 문자열에서 비교할 수치 표현을 추출한다.
def _numeric_values(text):
    from decimal import Decimal, InvalidOperation
    out = []
    for token in _NUM.findall(text):
        # 명백한 천 단위 구분만 동일한 숫자로 인정한다.
        normal = token.replace(',', '') if re.fullmatch(r'\d{1,3}(?:,\d{3})+(?:\.\d+)?', token) else token
        try:
            out.append(Decimal(normal))
        except InvalidOperation:
            out.append(normal)
    return out

# 검토 판정에 포함된 주장과 근거를 수집한다.
def claims(value):
    values = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    return {literal(part): part for v in values if isinstance(v, str) for part in review_segments(v) if literal(part)}

# 직접 인용한 문장과 수치/극성만 다른 명백한 모순. 모델이 정상이라 해도 확인한다.
def literal_mutation_issues(draft, segments):
    from extraction.semantic_references import quote_indices
    from extraction.structured_contracts import SemanticIssue, SemanticTarget
    source = {literal(s): n for n, s in enumerate(segments)}
    signatures = defaultdict(list)
    for text, n in source.items():
        if _NUM.search(text):
            signatures[_NUM.sub('#', text)].append((text, n))
    errors = []
    for f in draft.fields:
        if f.path in SYSTEM_OWNED_PATHS:
            continue
        # 원문 위치가 실제로 연결된 동일 문장만 검사한다.
        cited = set(quote_indices(f.quotes, segments))
        for text, claim in claims(f.value).items():
            if text in source or len(text) < 8:
                continue
            matches = {n for original, n in signatures.get(_NUM.sub('#', text), [])
                       if n in cited and original != text and _NUM.search(text)
                       and _numeric_values(original) != _numeric_values(text)}
            for negative, positive in _NEG_PAIRS:
                for a,b in ((negative,positive),(positive,negative)):
                    if text.count(a) != 1:
                        continue
                    opposite = text.replace(a,b,1)
                    if opposite in source and source[opposite] in cited:
                        matches.add(source[opposite])
            if matches:
                errors.append(SemanticIssue(kind='distorted', description='직접 근거와 숫자 또는 허용/금지 표현이 달라진 주장: '+claim,
                              source_indices=sorted(matches), targets=[SemanticTarget(path=f.path,local_key=f.local_key,action='upsert')]))
    return errors

# 완전 삭제한 원문 문장 자체가 다른 값에도 없으면 자동 승인하지 않는다. 짧은 값, 이름, 우선순위, 추론된 문장은 이 리터럴 규칙의 대상이 아니다.
def lost_literal_deletions(changes, after, segments):
    from extraction.semantic_references import quote_indices
    from extraction.structured_contracts import SemanticIssue, SemanticTarget
    source = {literal(s): n for n,s in enumerate(segments) if len(literal(s)) >= 12}
    kept = {k for f in after.fields for k in claims(f.value)}
    result = []
    for c in changes:
        before = c['before']
        if not before or c['after'] is not None or c['path'] in SYSTEM_OWNED_PATHS:
            continue
        refs = set(quote_indices(before['quotes'], segments))
        lost = {source[k] for k in claims(before['value']) if k in source and k not in kept and source[k] in refs}
        if lost:
            result.append(SemanticIssue(kind='regression', description='직접 원문 사실 전체가 삭제되어 다른 저장 위치에서 확인되지 않아 자동 채택을 보류함.',
                          source_indices=sorted(lost), targets=[SemanticTarget(path=c['path'],local_key=c['local_key'],action='upsert')]))
    return result
