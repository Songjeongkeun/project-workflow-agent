# Gemini Developer API 연결. 업무 계약 및 복구 정책은 기존 공통 Agent에 둔다.
from dataclasses import dataclass
from copy import deepcopy
from functools import cached_property
from hashlib import sha256
import os
import re
from time import monotonic

from core.model_runtime import ModelError, current_transport_scope
from providers.common.transport import serialize_payload, OUTPUT_LIMIT
from providers.gemini.response import parse_gemini_response
from providers.gemini.review_response import select_wire_contract, restore_review_contract
from providers.gemini.recovery import api_error_diagnostics, attach_retry_backoff, is_native_schema_rejection
from storage.initial_resume import current_initial_resume, WireReply, digest
from providers.gemini.schema_adapter import SchemaPlan, prepare_schema, schema_json
from providers.gemini.prompt_optimizer import build_system_instruction
from providers.gemini.token_policy import thinking_for, output_for
from providers.gemini.rate_limiter import RateLimiter

# 기본값일 뿐 모델 허용 목록은 아니다. 실제 지원 여부는 Gemini API가 판단한다.
DEFAULT_MODEL = 'gemini-3.8-flash'
INDEPENDENT_REVIEW_MODELS = frozenset({DEFAULT_MODEL, 'gemini-3.5-flash-lite', 'gemini-4-hydrogen'})
# 미설정 시 API에 thinking_config를 보내지 않고 모델의 기본 정책을 사용한다.
DEFAULT_THINKING_LEVEL = None
THINKING_LEVELS = frozenset({'MINIMAL', 'LOW', 'MEDIUM', 'HIGH'})


def _env_limit(name):
    value = os.getenv(name)
    if value is None or not value.strip():
        return None
    try:
        result = int(value)
    except ValueError as exc:
        raise ModelError(f'{name}은 양의 정수로 설정해 줘.', kind='request_rejected') from exc
    if result <= 0:
        raise ModelError(f'{name}은 양의 정수로 설정해 줘.', kind='request_rejected')
    return result


@dataclass(frozen=True)
class GeminiSettings:
    model: str = DEFAULT_MODEL
    thinking_level: str | None = DEFAULT_THINKING_LEVEL
    schema_mode: str = 'auto'
    thinking_profile: str = 'default'
    output_policy: str = 'baseline'
    rpm_limit: int | None = None
    tpm_limit: int | None = None
    rpd_limit: int | None = None

    def __post_init__(self):
        if isinstance(self.model, str):
            object.__setattr__(self, 'model', self.model.strip())
        if isinstance(self.thinking_level, str):
            object.__setattr__(self, 'thinking_level', self.thinking_level.strip().upper())
        for name in ('schema_mode', 'thinking_profile', 'output_policy'):
            value = getattr(self, name)
            if isinstance(value, str):
                object.__setattr__(self, name, value.strip().lower())

    # 독립 검토에 사용할 Gemini 모델을 제공한다.
    @property
    def review_model(self):
        return self.model

    # 환경 변수에서 Gemini 실행 설정을 읽는다.
    @classmethod
    def from_env(cls):
        return cls(os.getenv('GEMINI_MODEL', DEFAULT_MODEL),
                   os.getenv('GEMINI_THINKING_LEVEL', DEFAULT_THINKING_LEVEL),
                   os.getenv('GEMINI_SCHEMA_MODE', 'auto'),
                   os.getenv('GEMINI_THINKING_PROFILE', 'default'),
                   os.getenv('GEMINI_OUTPUT_POLICY', 'baseline'),
                   _env_limit('GEMINI_RPM_LIMIT'), _env_limit('GEMINI_TPM_LIMIT'),
                   _env_limit('GEMINI_RPD_LIMIT'))

    # 요청 역할에 맞는 모델과 설정을 확인한다.
    def select(self, review=False):
        if not isinstance(self.model, str) or not re.fullmatch(r'(?:models/)?[A-Za-z0-9][A-Za-z0-9._-]*', self.model):
            raise ModelError('GEMINI_MODEL에 유효한 모델 ID를 설정해 줘.', kind='request_rejected')
        if self.thinking_level is not None and (
            not isinstance(self.thinking_level, str) or self.thinking_level not in THINKING_LEVELS
        ):
            raise ModelError('GEMINI_THINKING_LEVEL은 MINIMAL, LOW, MEDIUM, HIGH 중 하나로 설정하거나 생략해 줘.', kind='request_rejected')
        for name, allowed in (('schema_mode', ('auto', 'guided')),
                              ('thinking_profile', ('default', 'balanced')),
                              ('output_policy', ('baseline', 'adaptive'))):
            if getattr(self, name) not in allowed:
                raise ModelError(f'GEMINI_{name.upper()}은 {", ".join(allowed)} 중 하나로 설정해 줘.', kind='request_rejected')
        for name in ('rpm_limit', 'tpm_limit', 'rpd_limit'):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value <= 0):
                raise ModelError(f'GEMINI_{name.upper()}은 양의 정수로 설정해 줘.', kind='request_rejected')
        return self.model

    # 응답 재생 여부 비교에 필요한 설정을 반환한다.
    def resume_options(self):
        # 로컬 속도 제한은 실제 요청 계약을 바꾸지 않는다. 전송 정책만 재개 조건에 포함한다.
        return {name:getattr(self, name) for name in ('schema_mode', 'thinking_profile', 'output_policy')}


def _new_client():
    key = os.getenv('GEMINI_API_KEY', '').strip()
    if not key:
        raise ModelError('GEMINI_API_KEY가 설정되지 않았어.', kind='authentication')
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise ModelError('google-genai SDK를 설치해 줘.', kind='request_rejected') from exc
    # SDK 내부 재시도를 끄고 명시적인 전송 복구 범위에서만 재시도한다.
    return genai.Client(api_key=key, vertexai=False, http_options=types.HttpOptions(
        timeout=600000, retry_options=types.HttpRetryOptions(attempts=1)))


def _reason(value):
    return str(getattr(value, 'value', value) or '').split('.')[-1].upper()


def _error(exc):
    code = getattr(exc, 'code', None) or getattr(exc, 'status_code', None)
    try:
        code = int(code)
    except (ValueError, TypeError):
        code = None
    if code in (401, 403):
        kind = 'authentication'
    elif code == 429:
        kind = 'rate_limited_transient'
    elif code == 408 or isinstance(exc, (ConnectionError, TimeoutError)) or type(exc).__name__ in {'ConnectError','ReadTimeout','ConnectTimeout','RemoteProtocolError','PoolTimeout','WriteTimeout'}:
        kind = 'connection'
    elif code is not None and 500 <= code < 600:
        kind = 'server_transient'
    else:
        kind = 'request_rejected'
    diagnostics = api_error_diagnostics(exc, code, kind)
    if kind == 'rate_limited_transient' and (diagnostics['provider_error_category'] == 'billing_or_daily_quota'
            or diagnostics.get('quota_scope') == 'daily'
            or 'BILLING_DISABLED' in diagnostics['provider_error_reasons']
            or 'BILLING_NOT_ACTIVE' in diagnostics['provider_error_reasons']):
        kind = 'quota_exhausted'
        diagnostics['retryable'] = False
    guidance = {
        'server_transient': 'Gemini 서버가 일시적으로 요청을 처리하지 못했어. 서비스 과부하 또는 서버 장애일 수 있어.',
        'rate_limited_transient': 'Gemini API 요청 제한에 도달했어.',
        'quota_exhausted': 'Gemini API 일일 할당량 또는 결제 설정을 확인해 줘.',
        'connection': 'Gemini API 연결 또는 응답 대기 중 문제가 발생했어.',
        'authentication': 'Gemini API Key 및 접근 권한을 확인해 줘.',
        'request_rejected': '모델 ID, 요청 설정, 추론 수준 지원 여부와 SDK 설정을 확인해 줘.',
    }[kind]
    error = ModelError(f'Gemini API 요청 실패 ({code if code is not None else kind}). {guidance}', kind=kind)
    error.provider_diagnostics = diagnostics
    if kind == 'quota_exhausted':
        error.pause_initial_resume = True
    return attach_retry_backoff(error, error.provider_diagnostics)


def _usage(response):
    u = getattr(response, 'usage_metadata', None)
    def count(name):
        v = getattr(u, name, None)
        return v if type(v) is int and v >= 0 else None
    inp, out, thoughts, cached, total, tools = (count(n) for n in (
        'prompt_token_count','candidates_token_count','thoughts_token_count',
        'cached_content_token_count','total_token_count','tool_use_prompt_token_count'))
    return dict(input_tokens=inp, output_tokens=out, reasoning_tokens=thoughts,
                cache_read_input_tokens=cached, cache_creation_input_tokens=None,
                total_tokens=total, tool_use_prompt_tokens=tools,
                # 캐시는 입력에 포함되어 있어 다시 합산하지 않는다.
                total_minus_known_components=(total-inp-out-(thoughts or 0)-(tools or 0)
                    if total is not None and inp is not None and out is not None else None))


class GeminiRuntime:
    def __init__(self, settings=None, *, client=None):
        self.settings = settings if settings is not None else GeminiSettings.from_env()
        self._client_override = client
        self._guided_only_schemas = set()

    # 실제 Gemini 요청에 사용할 SDK 클라이언트를 준비한다.
    @cached_property
    def client(self):
        return self._client_override if self._client_override is not None else _new_client()

    # 이 실행에서 Gemini 할당량을 계산할 제한기를 가져온다.
    @cached_property
    def limiter(self):
        return RateLimiter(self.settings.rpm_limit, self.settings.tpm_limit, self.settings.rpd_limit)

    # Gemini 요청을 전송하고 응답과 오류를 공통 형식으로 처리한다.
    def request(self, payload, system, task, response_format, *, review=False, trace=None):
        model = self.settings.select(review)
        independent = model.removeprefix('models/') in INDEPENDENT_REVIEW_MODELS
        thinking_level, thinking_policy = thinking_for(self.settings, payload, response_format.__name__, review=review)
        try:
            wire_payload = payload
            if not review and response_format.__name__ == 'InitialSlotResponse':
                task += ('\n원문에 명시된 미정은 결정값 없이 policies.open_considerations에 보존한다. '
                         '데이터의 조건부 필수는 data_rules.input_validation에 데이터명과 조건을 함께 '
                         '기록하고, 그 항목의 required는 null로 둔다. 분할 응답에서는 이번 영역의 필드만 사용한다.')
            if independent:
                from providers.gpt.contract_guidance import guide_request
                wire_payload, task = guide_request(payload, task, response_format.__name__, review=review)
                if review:
                    from extraction.form_completion import form_completion_review_guidance
                    task += form_completion_review_guidance(payload)
                if review and response_format.__name__ == 'CompletionReferenceReview':
                    from providers.gemini.review_response import EXPLICIT_UNDECIDED_GUIDANCE
                    task += '\n' + EXPLICIT_UNDECIDED_GUIDANCE
                if review and response_format.__name__ == 'CoverageReadResponse':
                    task += ('\n원문에 미정이라고 명시한 사실도 문서에 남겨야 한다. '
                             '미정 상태가 실제 필드에 있으면 represented, 없으면 unresolved로 검토한다. '
                             '구체적인 결정이 아직 없다는 이유만으로 미정 상태의 누락을 통과시키지 않는다.')
            data = serialize_payload(wire_payload)
            if review and response_format.__name__ == 'TurnReview':
                from core.review_transport import compact_review_payload, INSTRUCTION
                wire = compact_review_payload(wire_payload)
                event = 'turn_review_transport'
            else:
                from core.semantic_transport import compact_recheck_source, compact_semantic_payload, INSTRUCTION
                wire = compact_semantic_payload(wire_payload, response_format.__name__, review=review)
                event = 'semantic_input_transport'
                if independent and review and response_format.__name__ == 'RecheckVerdict':
                    wire, INSTRUCTION = compact_recheck_source(wire_payload, wire, INSTRUCTION)
            if wire is not wire_payload:
                compact_data = serialize_payload(wire)
                if trace:
                    trace(event, {'format': wire['transport_format'], 'contract': response_format.__name__,
                                  'original_chars': len(data), 'wire_chars': len(compact_data), 'instruction_chars': len(INSTRUCTION)})
                data = compact_data
                task += '\n' + INSTRUCTION
        except (TypeError, ValueError) as exc:
            raise ModelError('모델 요청 데이터가 JSON으로 직렬화되지 않아.', kind='request_payload') from exc
        # 정확성 감사의 상태만 단일 인덱스 객체로 전송한다. 내부 검증 계약은 유지한다.
        task, wire_format = select_wire_contract(payload, task, response_format, review=review)
        plan = prepare_schema(wire_format.model_json_schema(), self.settings.schema_mode)
        max_tokens, output_policy = output_for(self.settings, payload, response_format.__name__,
                                               review=review, thinking_level=thinking_level)
        base_context = dict(provider='gemini', model=model, role='review' if review else 'generate',
                       contract=response_format.__name__, wire_contract=wire_format.__name__, thinking_level=thinking_level,
                       thinking_policy=thinking_policy, thinking_profile=self.settings.thinking_profile,
                       max_tokens=max_tokens, output_policy=output_policy,
                       review_phase=payload.get('review_phase'), extraction_part=payload.get('extraction_part'),
                       repair_kind=payload.get('repair_kind'))
        contents = '<input_data format="json">\n'+data+'\n</input_data>'
        checkpoint = current_initial_resume()
        scope = current_transport_scope()

        def build_wire(selected_plan):
            native = selected_plan.native is not None
            schema = schema_json(selected_plan.native if native else selected_plan.original)
            system_text = build_system_instruction(system, task, selected_plan)
            context = dict(base_context, output_mode=selected_plan.mode,
                           schema_selection_reason=selected_plan.reason)
            config = dict(system_instruction=system_text, response_mime_type='application/json',
                          max_output_tokens=max_tokens, candidate_count=1)
            if native:
                config['response_json_schema'] = selected_plan.native
            if thinking_level is not None:
                config['thinking_config'] = {'thinking_level':thinking_level, 'include_thoughts':False}
            key = digest({'model': model, 'role': context['role'], 'contract': context['contract'],
                          'stage': scope.stage if scope is not None else None,
                          'contents': contents, 'config': config})
            return system_text, schema, context, config, key

        selected = build_wire(plan)
        primary_key = selected[-1]
        alternate = None
        schema_key = None
        if plan.native is not None:
            alternate = build_wire(SchemaPlan(plan.original, None, 'native_schema_rejected'))
            schema_key = digest({'model': model, 'schema': plan.native})
            if checkpoint is not None and checkpoint.uses_guided_fallback(primary_key, alternate[-1]):
                selected = alternate
                self._guided_only_schemas.add(schema_key)
            elif (schema_key in self._guided_only_schemas and (checkpoint is None or
                    (checkpoint.cursor == len(checkpoint.record.replies) and checkpoint.paused is None))):
                # 이미 거부된 동일 Schema는 새 호출에서 다시 시도하지 않는다.
                # 과거 응답의 재생에는 반드시 당시의 정확한 요청을 사용한다.
                if checkpoint is not None:
                    checkpoint.remember_guided_fallback(primary_key, alternate[-1])
                selected = alternate
                if trace:
                    trace('gemini_native_schema_fallback', dict(base_context, reason='known_schema_rejection',
                                                                extra_http_request=False))
        system_text, schema, context, config, key = selected
        reply = checkpoint.next_reply(key) if checkpoint is not None else None
        if reply is not None:
            if trace:
                trace('initial_response_replayed', dict(context, request_sha256=key,
                    prior_usage=reply.usage, model_version=reply.model_version, new_http_request=False))
        else:
            client = self.client  # SDK 초기화 실패는 HTTP 시도로 집계하지 않는다.
            content_bytes = contents.encode('utf-8')
            while True:
                system_text, schema, context, config, key = selected
                system_bytes = system_text.encode('utf-8')
                native_bytes = len(schema.encode('utf-8')) if 'response_json_schema' in config else 0
                # UTF-8 바이트 수는 보수적인 로컬 추정치일 뿐 실제 Gemini 토큰 수가 아니다.
                estimated_input = len(system_bytes)+len(content_bytes)+native_bytes+256
                try:
                    ticket = self.limiter.reserve(estimated_input, trace=trace)
                except ModelError as error:
                    if trace:
                        trace('gemini_local_request_blocked', dict(context, kind=error.kind, **getattr(error, 'provider_diagnostics', {})))
                    if checkpoint is not None and getattr(error, 'pause_initial_resume', False):
                        checkpoint.pause(error)
                    raise
                if trace:
                    trace('gemini_request', dict(context,
                        system_prompt_sha256=sha256(system_bytes).hexdigest(),
                        input_data_sha256=sha256(content_bytes).hexdigest(),
                        system_chars=len(system_text), system_utf8_bytes=len(system_bytes),
                        input_data_chars=len(contents), input_data_utf8_bytes=len(content_bytes),
                        schema_chars=len(schema), schema_utf8_bytes=len(schema.encode('utf-8')),
                        schema_sha256=sha256(schema.encode('utf-8')).hexdigest(), wire_request_sha256=key,
                        source_chars=len(payload.get('source_text') or ''),
                        source_segment_count=len(payload.get('source_segments') or []),
                        text_utf8_bytes=len(system_bytes)+len(content_bytes),
                        native_schema_utf8_bytes=native_bytes,
                        wire_input_utf8_bytes=len(system_bytes)+len(content_bytes)+native_bytes,
                        local_input_token_estimate=estimated_input,
                        sdk_http_attempts=1, response_mime_type=config['response_mime_type'],
                        temperature='provider_default', top_p='provider_default', top_k='provider_default'))
                if checkpoint is not None:
                    checkpoint.note_http_attempt()
                started = monotonic()
                try:
                    response = client.models.generate_content(model=model,
                        contents=contents, config=deepcopy(config))
                except ModelError:
                    raise
                except Exception as exc:
                    error = _error(exc)
                    if trace:
                        trace('gemini_api_error', dict(context, kind=error.kind,
                            latency_ms=(monotonic()-started)*1000, **error.provider_diagnostics))
                    if (alternate is not None and selected is not alternate
                            and is_native_schema_rejection(exc, error.provider_diagnostics)):
                        # 동일 모델/업무 계약/자료/추론 한도 유지. 명시적 Schema 400에
                        # 한해서만 원래 전송 형식으로 한 번 대체한다.
                        if checkpoint is not None:
                            checkpoint.remember_guided_fallback(primary_key, alternate[-1])
                        self._guided_only_schemas.add(schema_key)
                        if trace:
                            trace('gemini_native_schema_fallback', dict(base_context, reason='provider_schema_rejection',
                                                                        extra_http_request=True))
                        selected = alternate
                        continue
                    scope = current_transport_scope()
                    if scope is not None and scope.wait_before_retry(error):
                        continue
                    if checkpoint is not None and (getattr(error, 'separate_transport_recovery', False)
                            or getattr(error, 'pause_initial_resume', False)):
                        checkpoint.pause(error)
                    raise error from exc
                break
            candidates = getattr(response, 'candidates', None) or []
            finish = _reason(getattr(candidates[0], 'finish_reason', None)) if candidates else ''
            blocked = bool(not candidates and getattr(getattr(response, 'prompt_feedback', None), 'block_reason', None))
            parts = getattr(getattr(candidates[0], 'content', None), 'parts', None) or [] if len(candidates) == 1 and finish == 'STOP' else []
            text = ''.join(p.text for p in parts if not getattr(p,'thought',False) and isinstance(getattr(p,'text',None),str)).strip()
            usage = _usage(response)
            self.limiter.reconcile(ticket, usage['input_tokens'])
            version = getattr(response, 'model_version', None)
            reply = WireReply(request_digest=key, finish=finish, candidate_count=len(candidates), blocked=blocked,
                              text=text, usage=usage, model_version=version if isinstance(version, str) else None)
            if trace:
                trace('token_usage', dict(context, **usage, stop_reason=finish,
                                          model_version=reply.model_version, latency_ms=(monotonic()-started)*1000))
            if checkpoint is not None:
                checkpoint.append_reply(reply)
        finish = reply.finish
        if finish == 'MAX_TOKENS':
            raise ModelError('Gemini 출력 상한에 도달했어. 불완전 응답은 저장하지 않아.',
                             kind='response_length' if max_tokens < OUTPUT_LIMIT else 'response_length_limit')
        if finish in {'SAFETY','RECITATION','BLOCKLIST','PROHIBITED_CONTENT','SPII','IMAGE_SAFETY'} or reply.blocked:
            raise ModelError('Gemini 응답이 차단됐어.', kind='refusal')
        if reply.candidate_count != 1 or finish != 'STOP':
            raise ModelError('Gemini 응답이 정상 완료되지 않았어.', kind='response_schema')
        text = reply.text
        if not text:
            raise ModelError('Gemini 최종 JSON이 비어 있어.', kind='response_schema')
        parsed = parse_gemini_response(text, wire_format, trace=trace)
        return restore_review_contract(parsed, response_format, trace=trace)
