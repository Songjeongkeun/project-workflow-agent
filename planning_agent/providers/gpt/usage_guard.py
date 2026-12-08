"""Optional, per-runtime spending guard for *new* GPT HTTP attempts.

Preflight uses a deliberately conservative UTF-8 byte estimate plus the full
configured output ceiling. It is NOT the provider's exact tokenizer or a dollar
limit. Reported totals replace the estimate after a response. Unknown usage
keeps the reservation charged. No model request or validation contract changes.
"""
from dataclasses import dataclass
import json
from threading import Lock

from core.model_runtime import GPT_USAGE_BUDGET_EXHAUSTED as BUDGET_ERROR, ModelError

# Cover request framing overhead without assuming a model-specific tokenizer.
INPUT_ESTIMATE_MARGIN = 1024


def _positive_limit(value, name):
    if value is not None and (type(value) is not int or value <= 0):
        raise ModelError(f'{name}에는 양의 정수를 지정해 줘.', kind='request_rejected')
    return value


def estimate_request_tokens(config):
    """Local conservative estimate, including native schema and output ceiling."""
    encoded = json.dumps(config, ensure_ascii=False, separators=(',', ':'),
                         allow_nan=False).encode('utf-8')
    return len(encoded) + INPUT_ESTIMATE_MARGIN + config['max_output_tokens']


def _count(value):
    return value if type(value) is int and value >= 0 else None


@dataclass(frozen=True)
class Reservation:
    number: int
    estimate: int


class GPTUsageGuard:
    """A sticky limit for one runtime (one CLI invocation, not all projects)."""
    def __init__(self, *, max_total_tokens=None, max_http_attempts=None):
        self.max_total_tokens = _positive_limit(max_total_tokens, '--gpt-max-total-tokens')
        self.max_http_attempts = _positive_limit(max_http_attempts, '--gpt-max-http-attempts')
        if self.max_total_tokens is None and self.max_http_attempts is None:
            raise ModelError('GPT 실행 한도를 하나 이상 지정해 줘.', kind='request_rejected')
        self._lock = Lock()
        self._sequence = 0
        self._attempts = 0
        self._pending = {}
        self._reported = 0
        self._unknown = 0
        self._unknown_attempts = 0
        self._components = dict(input_tokens=0, output_tokens=0, reasoning_tokens=0,
                                cache_read_input_tokens=0)
        self._component_reports = {k: 0 for k in self._components}
        self._blocked_reason = None

    def _snapshot(self):
        pending = sum(r.estimate for r in self._pending.values())
        accounted = self._reported + self._unknown + pending
        return dict(scope='runtime_new_http_attempts', estimate_policy='utf8_json_bytes_plus_margin_and_full_output',
                    max_total_tokens=self.max_total_tokens, max_http_attempts=self.max_http_attempts,
                    http_attempts=self._attempts, reported_total_tokens=self._reported,
                    unknown_usage_reserved_tokens=self._unknown, unknown_usage_attempts=self._unknown_attempts,
                    in_flight_reserved_tokens=pending, accounted_tokens=accounted,
                    remaining_tokens=(None if self.max_total_tokens is None else
                                      max(0, self.max_total_tokens-accounted)),
                    blocked_reason=self._blocked_reason,
                    reported_components=dict(self._components),
                    component_report_counts=dict(self._component_reports))

    def snapshot(self):
        with self._lock:
            return self._snapshot()

    def reserve(self, config, *, trace=None):
        estimate = estimate_request_tokens(config)
        with self._lock:
            reason = self._blocked_reason
            if reason is None and self.max_http_attempts is not None and self._attempts >= self.max_http_attempts:
                reason = 'http_attempt_limit'
            if (reason is None and self.max_total_tokens is not None and
                    self._snapshot()['accounted_tokens'] + estimate > self.max_total_tokens):
                reason = 'estimated_token_limit'
            if reason is not None:
                self._blocked_reason = reason
                data = dict(self._snapshot(), next_request_estimated_tokens=estimate)
                reservation = None
            else:
                self._sequence += 1
                self._attempts += 1
                reservation = Reservation(self._sequence, estimate)
                self._pending[reservation.number] = reservation
                data = dict(self._snapshot(), request_estimated_tokens=estimate)
        if reservation is None:
            if trace:
                trace('gpt_usage_budget_blocked', data)
            raise ModelError('설정한 GPT 실행 한도로 다음 API 요청을 보내지 않았어요. '
                             f'사유={reason}, 호출={data["http_attempts"]}, '
                             f'집계·예약 토큰={data["accounted_tokens"]}, '
                             f'다음 요청 예상={estimate}.', kind=BUDGET_ERROR, issues=[reason])
        if trace:
            try:
                trace('gpt_usage_budget_reserved', data)
            except BaseException:
                self.cancel_unsent(reservation)
                raise
        return reservation

    def cancel_unsent(self, reservation):
        """Release only an attempt that did not reach the SDK send boundary."""
        with self._lock:
            if self._pending.pop(reservation.number) != reservation:
                raise RuntimeError('Invalid GPT reservation')
            self._attempts -= 1

    def settle(self, reservation, usage=None, *, trace=None):
        # Reasoning is already in output; cache reads are already in input.
        # Never add either again. If the reported total is inconsistent, use
        # the larger available total; missing totals use the full reservation.
        usage = usage or {}
        inp, out, total = (_count(usage.get(k)) for k in ('input_tokens', 'output_tokens', 'total_tokens'))
        known = (inp or 0) + (out or 0)
        reported = max(total, known) if total is not None else (known if inp is not None and out is not None else None)
        with self._lock:
            if self._pending.pop(reservation.number) != reservation:
                raise RuntimeError('Invalid GPT reservation')
            for k in self._components:
                value = _count(usage.get(k))
                if value is not None:
                    self._components[k] += value
                    self._component_reports[k] += 1
            if reported is None:
                self._unknown += max(reservation.estimate, known)
                self._unknown_attempts += 1
            else:
                self._reported += reported
            data = self._snapshot()
            if self.max_total_tokens is not None and data['accounted_tokens'] > self.max_total_tokens:
                # A local estimate is not a guaranteed provider-side upper bound.
                # Keep the received response, but stop subsequent paid requests.
                self._blocked_reason = self._blocked_reason or 'accounted_token_limit'
                data = self._snapshot()
            data = dict(data, request_estimated_tokens=reservation.estimate,
                        request_reported_tokens=reported,
                        usage_uncertain=reported is None,
                        actual_or_estimated_overrun=(self.max_total_tokens is not None and
                                                     data['accounted_tokens'] > self.max_total_tokens))
        if trace:
            trace('gpt_usage_budget_settled', data)
