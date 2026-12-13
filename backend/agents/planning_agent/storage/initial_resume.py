# 최초 분석 응답을 안전하게 저장하고 동일한 요청에서만 재생한다.
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import json
import math
from time import time
from pathlib import Path
import re
import sys

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, ValidationError
import pydantic
from core.model_runtime import ModelError
from core.planning_schema import ProjectState
from storage.atomic_io import atomic_write, json_text


# 최초 분석 기록이 안전하게 재개될 수 없을 때 사용하는 오류다.
class ResumeError(ValueError):
    pass


# JSON 값을 일정한 순서로 직렬화해 해시를 계산한다.
def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             allow_nan=False, separators=(',', ':')).encode('utf-8')).hexdigest()


# 현재 프로젝트 상태의 해시를 계산한다.
def state_digest(state):
    return digest(state.model_dump(mode='json'))


# 소스·템플릿 파일과 실행 버전으로 최초 분석 재개에 사용할 해시를 만든다.
def code_fingerprint(root):
    # 프롬프트/검증기/템플릿 변경 또는 Python/Pydantic 변경 시 기존 응답의 자동 재생을 차단한다.
    root = Path(root)
    files = []
    for path in root.rglob('*.py'):
        relative = path.relative_to(root)
        if relative.parts[0] in ('core', 'providers', 'storage', 'extraction', 'questions', 'proposals', 'updates', 'document') or str(relative) in ('main.py', 'planning_agent.py', 'planning_graph.py'):
            files.append(path)
    for path in (root / 'templates').glob('*'):
        if path.is_file():
            files.append(path)
    return digest({'python': list(sys.version_info[:2]), 'pydantic': pydantic.__version__,
                   'files': [(p.relative_to(root).as_posix(), sha256(p.read_bytes()).hexdigest())
                             for p in sorted(files)]})


_USAGE_KEYS = ('input_tokens', 'output_tokens', 'reasoning_tokens', 'cache_read_input_tokens',
               'cache_creation_input_tokens', 'total_tokens', 'tool_use_prompt_tokens',
               'total_minus_known_components')


# 실제 모델 응답과 요청 해시 및 사용량을 재개 기록에 담는다.
class WireReply(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    request_digest: StrictStr
    finish: StrictStr
    candidate_count: StrictInt
    blocked: StrictBool
    text: StrictStr
    usage: dict[str, StrictInt | None]
    model_version: StrictStr | None = None


# 최초 분석 재개에 필요한 상태와 모델 응답 이력을 정의한다.
class ResumeRecord(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    version: StrictInt = 1
    identity: dict[str, StrictStr | None]
    base: dict
    guards: list[StrictStr]
    replies: list[WireReply]
    http_attempts: StrictInt = 0
    executions: StrictInt = 0
    retry_not_before: float | None = None
    guided_fallbacks: dict[StrictStr, StrictStr] = Field(default_factory=dict)


_active = ContextVar('initial_analysis_resume', default=None)


# 현재 요청에서 활성화된 최초 분석 재개 세션을 가져온다.
def current_initial_resume():
    return _active.get()


# 요청 동안 재개 세션을 활성화하고 종료 시 이전 상태로 복원한다.
@contextmanager
def activate_initial_resume(session):
    token = _active.set(session)
    try:
        yield session
    finally:
        _active.reset(token)


# 최초 분석의 응답 저장과 안전한 재생 및 중단 처리를 관리한다.
class InitialResume:
    # 재개 기록과 기준 프로젝트 상태 및 응답 위치를 초기화한다.
    def __init__(self, path, record):
        self.path = Path(path)
        self.record = record
        self.baseline = ProjectState.model_validate(record.base)
        self.cursor = 0
        self.replayed = 0
        self.paused = None
        self.invalid = False
        self.prior_reply_count = len(record.replies)
        self.prior_attempt_count = record.http_attempts

    # 기존 최초 분석 재개 기록을 열거나 새 기록을 시작한다.
    @classmethod
    def open(cls, path, identity, state, *, base=None):
        path = Path(path)
        try:
            if path.exists():
                envelope = json.loads(path.read_bytes())
                if set(envelope) != {'record', 'sha256'} or digest(envelope['record']) != envelope['sha256']:
                    raise ResumeError('최초 분석 재개 기록의 무결성을 확인할 수 없어요. 기존 초안은 유지했어요.')
                record = ResumeRecord.model_validate(envelope['record'], strict=True)
                if (record.version != 1 or record.identity != identity or state_digest(state) not in record.guards):
                    raise ResumeError('원문·프로젝트 상태·모델 설정 또는 코드가 변경되어 기존 분석을 안전하게 재개할 수 없어요. 초안은 유지했어요.')
            else:
                if base is None:
                    raise ResumeError('안전하게 재개할 최초 분석 기록이 없어요. 기존 초안은 유지했어요.')
                record = ResumeRecord(identity=identity, base=base.model_dump(mode='json'),
                                      guards=[state_digest(state)], replies=[])
            session = cls(path, record)
            baseline = session.baseline
            if (baseline.initial_input_status != 'accepted' or baseline.initial_analysis_status != 'pending'
                    or baseline.initial_document_id != state.initial_document_id
                    or baseline.initial_document_digest != state.initial_document_digest
                    or baseline.initial_registered_at != state.initial_registered_at
                    or baseline.initial_template_version != state.initial_template_version
                    or record.http_attempts < len(record.replies) or record.executions < 0
                    or not record.guards or len(record.guards) > 2
                    or any(not re.fullmatch(r'[a-f0-9]{64}', g) for g in record.guards)
                    or any(not re.fullmatch(r'(?:0|[1-9][0-9]*):[a-f0-9]{64}', address)
                           or address.rsplit(':', 1)[-1] == alternate
                           or not re.fullmatch(r'[a-f0-9]{64}', alternate)
                           for address, alternate in record.guided_fallbacks.items())
                    or any(not re.fullmatch(r'[a-f0-9]{64}', r.request_digest)
                           or r.candidate_count < 0 or set(r.usage) != set(_USAGE_KEYS)
                           or any(v is not None and v < 0 for k,v in r.usage.items()
                                  if k != 'total_minus_known_components') for r in record.replies)):
                raise ResumeError('최초 분석 재개 기록의 원문 또는 호출 이력이 올바르지 않아요.')
            if record.retry_not_before is not None:
                if not math.isfinite(record.retry_not_before) or record.retry_not_before < 0:
                    raise ResumeError('서버 재시도 대기 기록이 올바르지 않아요.')
                remaining = record.retry_not_before - time()
                if remaining > 0:
                    raise ResumeError(f'서버 또는 로컬 한도의 최소 대기 시간이 아직 지나지 않았어요. '
                                      f'남은 시간은 약 {math.ceil(remaining / 60)}분이에요. 시간이 지난 후 /retry-initial을 다시 실행해 주세요.')
            record.retry_not_before = None
            record.executions += 1
            session._save()
            return session
        except ResumeError:
            raise
        except (OSError, ValueError, TypeError, ValidationError, KeyError) as exc:
            raise ResumeError('최초 분석 재개 기록을 읽거나 저장할 수 없어요. 기존 초안은 유지했어요.') from exc

    # 현재 최초 분석 재개 기록을 무결성 해시와 함께 저장한다.
    def _save(self):
        payload = self.record.model_dump(mode='json')
        try:
            atomic_write(self.path, json_text({'record': payload, 'sha256': digest(payload)}))
        except (OSError, ValueError) as exc:
            self.invalid = True
            raise ResumeError('최초 분석 재개 기록을 저장하지 못했어요. 안전을 위해 분석을 중단했어요.') from exc

    # 기록의 기준 상태와 범위가 유효한지 확인한다.
    def require_valid(self):
        if self.invalid:
            raise ResumeError('최초 분석 재개 기록과 실제 요청이 일치하지 않아 중단했어요. 기존 초안은 유지했어요.')

    # 요청 해시와 일치하는 저장 응답의 다음 항목을 읽는다.
    def next_reply(self, key):
        self.require_valid()
        if self.paused is not None:
            error = ModelError(str(self.paused), kind=self.paused.kind)
            error.separate_transport_recovery = True
            raise error
        if self.cursor == len(self.record.replies):
            return None
        reply = self.record.replies[self.cursor]
        if reply.request_digest != key:
            self.invalid = True
            self.require_valid()
        self.cursor += 1
        self.replayed += 1
        return reply.model_copy(deep=True)

    # 이전에 안내형 응답으로 전환한 스키마인지 확인한다.
    def uses_guided_fallback(self, primary, alternate):
        self.require_valid()
        known = self.record.guided_fallbacks.get(f'{self.cursor}:{primary}')
        if known is None:
            return False
        if known != alternate:
            self.invalid = True
            self.require_valid()
        return True

    # 안내형 응답으로 바꾼 스키마를 다음 재개 때 재사용하도록 보존한다.
    def remember_guided_fallback(self, primary, alternate):
        # 실제 원 요청/대체 요청의 해시를 저장한다. 단순히 다음 응답의
        # 해시가 다르다는 이유로 임의의 계약을 수용하지 않는다.
        self.require_valid()
        address = f'{self.cursor}:{primary}'
        if (self.paused is not None or self.cursor != len(self.record.replies)
                or primary == alternate or any(not re.fullmatch(r'[a-f0-9]{64}', k) for k in (primary, alternate))
                or self.record.guided_fallbacks.get(address, alternate) != alternate):
            self.invalid = True
            self.require_valid()
        self.record.guided_fallbacks[address] = alternate
        self._save()

    # 네트워크 전송 시도를 재개 기록에 반영한다.
    def note_http_attempt(self):
        self.require_valid()
        self.record.http_attempts += 1
        self._save()

    # 받은 응답을 재개 기록에 원자적으로 추가한다.
    def append_reply(self, reply):
        self.require_valid()
        if self.cursor != len(self.record.replies):
            self.invalid = True
            self.require_valid()
        self.record.replies.append(reply.model_copy(deep=True))
        self.cursor += 1
        self._save()

    # 재개할 수 있도록 현재 중단 상태와 대기 정보를 기록한다.
    def pause(self, error):
        # 실제 전송 실패 후에는 더 이상 다음 단계로 넘어가 새 HTTP 호출을 하지 않는다.
        self.paused = error
        delay = getattr(getattr(error, 'retry_backoff', None), 'retry_after_seconds', None)
        if delay is None:
            # 일일 할당량 오류에는 자동 재시도 정책이 없지만 서버 RetryInfo는 보존한다.
            diagnostics = getattr(error, 'provider_diagnostics', {})
            if isinstance(diagnostics, dict):
                delay = diagnostics.get('retry_after_seconds')
        if isinstance(delay, (int, float)) and not isinstance(delay, bool) and math.isfinite(delay) and delay >= 0:
            self.record.retry_not_before = time() + delay
        self._save()

    # 최초 분석을 저장하기 전에 재개 기록을 정리한다.
    def prepare_commit(self, before, after):
        self.require_valid()
        if state_digest(before) not in self.record.guards or self.cursor != len(self.record.replies):
            self.invalid = True
            self.require_valid()
        # 기존 상태 또는 새 상태 어느 쪽에서 프로세스가 중단돼도 원자적 프로젝트 저널과 일치한다.
        self.record.guards = list(dict.fromkeys([state_digest(before), state_digest(after)]))
        self._save()

    # 최초 분석 결과가 저장된 사실을 재개 기록에 반영한다.
    def committed(self, state):
        self.require_valid()
        if state_digest(state) not in self.record.guards:
            self.invalid = True
            self.require_valid()
        self.record.guards = [state_digest(state)]
        self._save()

    # 저장 응답과 새 HTTP 요청의 사용량을 요약한다.
    def summary(self):
        usage = {}
        missing = {}
        for key in _USAGE_KEYS:
            reported = [r.usage[key] for r in self.record.replies if r.usage[key] is not None]
            usage[key] = sum(reported) if reported else None
            missing[key] = len(self.record.replies) - len(reported)
        return {'model': self.record.identity['model'], 'thinking_level': self.record.identity['thinking_level'],
                'executions': self.record.executions, 'replayed_responses_this_execution': self.replayed,
                'http_attempts_this_execution': self.record.http_attempts - self.prior_attempt_count,
                'http_attempts_total': self.record.http_attempts,
                'recorded_http_responses': len(self.record.replies),
                'attempts_without_recorded_response': self.record.http_attempts-len(self.record.replies),
                'new_responses_this_execution': len(self.record.replies)-self.prior_reply_count,
                'usage': usage, 'missing_usage_fields': missing,
                'guided_fallback_requests': len(self.record.guided_fallbacks),
                'paused': self.paused is not None, 'pause_kind': getattr(self.paused, 'kind', None),
                'retry_not_before_epoch': self.record.retry_not_before, 'invalid': self.invalid}

    # 복구 불가한 최초 검토가 실패하면 검증된 기준 상태에서 다시 시작한다.
    def restart_failed_review(self):
        self.require_valid()
        # 같은 의미 실패를 반복할 응답을 폐기하기 전에 기존 사용량을 저장한다. 새 응답은 별도로 집계한다.
        archive = self.path.with_suffix(f'.attempt-{self.record.executions - 1}.usage.json')
        atomic_write(archive, json_text(self.summary()))
        self.record.replies = []
        self.record.guided_fallbacks = {}
        self.record.http_attempts = 0
        self.prior_reply_count = 0
        self.prior_attempt_count = 0
        self._save()

    # 최초 분석 재개 세션을 종료한다.
    def finish(self):
        self.require_valid()
        # 성공 또는 재개 불가 종료 후에는 원문이 포함된 응답을 계속 보관하지 않는다.
        atomic_write(self.path.with_suffix('.usage.json'), json_text(self.summary()))
        self.path.unlink(missing_ok=True)
