# 출시 목록 생략과 명시적 제외를 구분해 근거 없는 출시 범위 변경 질문을 차단한다.

import re

_SCOPE_PATH = 'release_scope.features.included_in_release'
_EXCLUSION = re.compile(
    r'제외|포함\s*하지|포함\s*안\s*|범위\s*밖|지원\s*하지|\b(?:exclude|excluded|not\s+included|out\s+of\s+scope|not\s+in\s+scope)\b',
    re.I,
)
_FEATURE = re.compile(r'FEAT-[0-9]+', re.I)


# 출시 범위 판정의 실제 대상 필드·행을 구성한다.
def scope_target(path):
    return path == _SCOPE_PATH


# 명시적 제외 표현의 최소 근거만 확인하며 의미 판단 자체를 대체하지 않는다.
def explicitly_excludes(feature, source_text):
    if not isinstance(feature, dict) or not isinstance(source_text, str):
        return False
    name = (feature.get('name') or '').strip()
    fid = (feature.get('id') or '').strip()
    text = ' '.join(source_text.split())
    for clause in re.split(r'[.!?。;\n]+', text):
        if not _EXCLUSION.search(clause):
            continue
        if (len(name) >= 3 and name.casefold() in clause.casefold()):
            return True
        if fid and re.search(r'(?<![A-Za-z0-9])'+re.escape(fid)+r'(?!\d)', clause,re.I):
            return True
    return False


# 원문에 지정 기능을 직접 제외한 근거가 있는지 확인한다.
def source_has_explicit_exclusion(feature, source_spans):
    return any(explicitly_excludes(feature, span) for span in source_spans)


# 단순 출시 목록 생략을 명시적 제외로 잘못 판단한 경우만 해당 기능을 찾는다.
def review_omission_claim(review, requirements, source_spans):
    if review.complete or not review.unresolved_reason:
        return None
    text = review.unresolved_reason
    if not (('included_in_release' in text or '출시' in text or 'release scope' in text.lower())
            and (re.search(r'목록.{0,80}(?:없|누락|명시되지|포함되지)', text)
                 or re.search(r'(?:not\s+(?:listed|mentioned|named)|absent\s+from\s+(?:the\s+)?list)',text,re.I))):
        return None
    features = (requirements.get('release_scope') or {}).get('features') or []
    ids = set(_FEATURE.findall(text.upper()))
    if len(ids) != 1:
        return None
    feature = next((f for f in features if str(f.get('id','')).upper() in ids),None)
    if not feature or feature.get('included_in_release') is not True:
        return None
    if source_has_explicit_exclusion(feature, source_spans):
        return None
    return feature['id']


# 직접 근거가 있는 명시적 제외에 한해 출시 포함 결정을 재확인하는 질문을 허용한다.
def verified_scope_question(target, question_evidence, requirements):
    if not scope_target(target.get('path')):
        return True
    public_id = target.get('public_id')
    feature = next((f for f in (requirements.get('release_scope') or {}).get('features',[])
                    if f.get('id')==public_id),None)
    if not feature or feature.get('included_in_release') is not True:
        return True
    return source_has_explicit_exclusion(feature, question_evidence)
