# 공급자 실행기가 만족해야 하는 공통 호출 계약. 실제 Pydantic 응답 계약은 기존 core에 둔다.
from typing import Protocol, TypeVar
from pydantic import BaseModel

Response = TypeVar('Response', bound=BaseModel)


class RuntimeSettings(Protocol):
    # 생성 요청에 사용할 모델 이름을 제공하는 공급자 계약이다.
    @property
    def model(self) -> str: ...

    # 독립 검토 요청에 사용할 모델 이름을 제공하는 공급자 계약이다.
    @property
    def review_model(self) -> str: ...


class ModelRuntime(Protocol):
    # 공급자의 실행 설정을 제공한다.
    @property
    def settings(self) -> RuntimeSettings: ...

    # 검증된 응답 형식에 맞춰 모델 요청을 실행하는 공급자 계약이다.
    def request(self, payload: dict, system: str, task: str,
                response_format: type[Response], *, review: bool = False,
                trace=None) -> Response: ...
