# 공급자 실행기가 만족해야 하는 공통 호출 계약. 실제 Pydantic 응답 계약은 기존 core에 둔다.
from typing import Protocol, TypeVar
from pydantic import BaseModel

Response = TypeVar('Response', bound=BaseModel)


class RuntimeSettings(Protocol):
    @property
    def model(self) -> str: ...

    @property
    def review_model(self) -> str: ...


class ModelRuntime(Protocol):
    @property
    def settings(self) -> RuntimeSettings: ...

    def request(self, payload: dict, system: str, task: str,
                response_format: type[Response], *, review: bool = False,
                trace=None) -> Response: ...
