"""선택적인 로컬 Gemini 호출 제한. 서버/다른 프로세스의 사용량은 알 수 없다.

단일 Runtime의 실제 HTTP 시도만 집계한다. 토큰 추정치에 추가 API 호출을 쓰지
않으며 응답의 실제 입력 토큰으로 보정한다. 실패한 요청은 보수적으로 유지한다.
"""
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, time as midnight
from time import monotonic, sleep, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from core.model_runtime import ModelError


@dataclass
class Ticket:
    started: float
    tokens: int


# 할당량 제한 오류와 재시도 단서를 구성한다.
def quota_error(message, delay):
    error = ModelError(message, kind='quota_exhausted')
    # 자동 재시도하지 않되 최초 분석의 기록은 보존한다.
    error.pause_initial_resume = True
    error.provider_diagnostics = {'http_status': None, 'provider_status': None,
        'provider_error_category': 'local_daily_limit', 'retry_after_seconds': delay,
        'retryable': False}
    return error


class RateLimiter:
    def __init__(self, rpm=None, tpm=None, rpd=None):
        self.rpm, self.tpm, self.rpd = rpm, tpm, rpd
        self.window = deque()
        self.day = None
        self.daily_attempts = 0
        self.zone = None
        if rpd is not None:
            try:
                self.zone = ZoneInfo('America/Los_Angeles')
            except ZoneInfoNotFoundError as exc:
                raise ModelError('일일 요청 제한을 사용하려면 tzdata를 설치해 줘.', kind='request_rejected') from exc

    def _daily_delay(self):
        if self.rpd is None:
            return None
        epoch = time()
        now = datetime.fromtimestamp(epoch, self.zone)
        if self.day != now.date():
            self.day, self.daily_attempts = now.date(), 0
        if self.daily_attempts >= self.rpd:
            reset = datetime.combine(now.date() + timedelta(days=1), midnight.min, tzinfo=self.zone)
            return max(0.0, reset.timestamp() - epoch)
        return None

    # Gemini 요청을 보내기 전에 예상 사용량을 예약한다.
    def reserve(self, estimated_input, *, trace=None):
        if self.rpm is None and self.tpm is None and self.rpd is None:
            return None
        while True:
            delay = self._daily_delay()
            if delay is not None:
                raise quota_error('설정한 로컬 Gemini 일일 요청 한도에 도달했어. 서버의 실제 할당량과는 다를 수 있어.', delay)
            now = monotonic()
            while self.window and now - self.window[0].started >= 60:
                self.window.popleft()
            tokens = sum(t.tokens for t in self.window)
            over_rpm = self.rpm is not None and len(self.window) >= self.rpm
            # 추정치만으로 단일 대형 요청을 영구 차단하지 않는다. 빈 창에서
            # 한 번 허용하고 실제 서비스 한도는 서버의 판단을 따른다.
            over_tpm = self.tpm is not None and bool(self.window) and tokens + estimated_input > self.tpm
            if not (over_rpm or over_tpm):
                ticket = Ticket(now, estimated_input)
                self.window.append(ticket)
                if self.rpd is not None:
                    self.daily_attempts += 1
                if trace:
                    trace('gemini_local_rate_reservation', {'window_attempts':len(self.window),
                        'estimated_input_tokens':estimated_input, 'window_reserved_input_tokens':tokens+estimated_input,
                        'single_estimate_exceeds_tpm': self.tpm is not None and estimated_input > self.tpm,
                        'daily_attempts_this_runtime': self.daily_attempts if self.rpd is not None else None})
                return ticket
            seconds = max(0.001, 60 - (now - self.window[0].started))
            if trace:
                trace('gemini_local_rate_wait', {'seconds':seconds, 'rpm':over_rpm, 'tpm':over_tpm})
            sleep(seconds)

    # 응답에서 확인한 사용량을 기준으로 예약량을 정산한다.
    @staticmethod
    def reconcile(ticket, input_tokens):
        if ticket is not None and type(input_tokens) is int and input_tokens >= 0:
            ticket.tokens = input_tokens
