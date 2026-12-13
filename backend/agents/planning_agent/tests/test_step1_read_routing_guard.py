# 그래프 실행 없이 검증된 조회 경로를 보호하는 동작을 검사한다.
from unittest.mock import patch
import pytest
from core.read_queries import read_message, stored_read_spec
from tests.test_v1866_regression import incident_state


@pytest.mark.parametrize('text', [
    '권한 정책과 화면 구성과 기술 스택을 보여줘.',
    '예외 처리랑 주요 기능이랑 기술 스택을 한꺼번에 알려 줘.',
    '보관 기간부터, 화면 구성, 기술 스택까지 정리 부탁해.',
    '기술 스택 / 출시 제외 / 보관 정책을 각각 확인하고 싶어.',
    '기술과 보관과 범위를 알고 싶어.\n확정한 내용만 설명해 줘.',
])
def test_compound_read_preserves_reviewed_route(text):
    template, state = incident_state()
    before = state.model_dump(mode='json')
    with patch('core.read_queries.query_spec', side_effect=AssertionError('no second text parse')):
        assert stored_read_spec(template, state, text) is None
        for kind in ('retention', 'excluded', 'technology', 'data'):
            output, status = read_message(template, state, text, spec={'kind': kind})
            assert status == 'success' and output
    assert state.model_dump(mode='json') == before
