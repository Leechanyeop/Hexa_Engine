from dataclasses import dataclass, field

from pydantic import BaseModel

from app.ai.client import LLMResult, Message, parse_structured


@dataclass
class FakeCall:
    system: str
    messages: list[Message]
    response_schema: type[BaseModel] | None
    max_tokens: int


@dataclass
class FakeLLMClient:
    """정해 둔 응답을 차례로 돌려주는 LLMClient. 항목이 예외면 그 예외를 던진다."""

    responses: list[str | BaseModel | Exception]
    provider: str = "fake"
    model: str = "fake-model"
    input_tokens: int = 100
    output_tokens: int = 50
    cost_usd: float = 0.001
    calls: list[FakeCall] = field(default_factory=list)

    async def generate(
        self,
        system: str,
        messages: list[Message],
        response_schema: type[BaseModel] | None = None,
        max_tokens: int = 4000,
    ) -> LLMResult:
        self.calls.append(FakeCall(system, messages, response_schema, max_tokens))
        if not self.responses:
            raise AssertionError("FakeLLMClient에 준비된 응답이 없습니다")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        text = response.model_dump_json() if isinstance(response, BaseModel) else response
        usage = {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": self.cost_usd,
            "model": self.model,
        }
        return LLMResult(
            text=text, parsed=parse_structured(text, response_schema, **usage), **usage
        )
