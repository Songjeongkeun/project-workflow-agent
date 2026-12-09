# 이전 import 경로와 모듈 패치 호환용. 구현은 providers/claude/runtime.py 한 곳에만 둔다.
import sys
from providers.claude import runtime as _runtime
sys.modules[__name__] = _runtime
