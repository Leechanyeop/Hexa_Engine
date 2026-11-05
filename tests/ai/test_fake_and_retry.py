import asyncio

import pytest
from pydantic import BaseModel

from app.ai.client import (
    LLMError,
    LLMRefusalError,
    LLMSchemaError,
    LLMTransientError,
    LLMTruncatedError,
    Message,
)
from app.ai.fake import FakeLLMClient
from app.ai.retry import RetryingLLMClient

MESSAGES = [Message(role="user", content="안녕")]


class Sample(BaseModel):
    name: str
    count: int


GOOD = '{"name": "a", "count": 1}'


def retrying(responses):
    fake = FakeLLMClient(responses)
    delays = []

    async def sleep(delay):
        delays.append(delay)

    return RetryingLLMClient(fake, sleep=sleep), fake, delays


def generate(client, schema=Sample):
    return asyncio.run(client.generate("시스템", MESSAGES, schema))


def test_fake_returns_parsed_result_and_records_call():
    fake = FakeLLMClient([GOOD])

    result = generate(fake)

    assert result.parsed == Sample(name="a", count=1)
    assert result.text == GOOD
    assert fake.calls[0].response_schema is Sample
    assert fake.calls[0].messages == MESSAGES


def test_fake_accepts_model_instance_and_plain_text():
    fake = FakeLLMClient([Sample(name="b", count=2), "그냥 글"])

    assert generate(fake).parsed == Sample(name="b", count=2)
    assert generate(fake, schema=None).parsed is None


def test_fake_raises_on_invalid_schema_with_usage():
    with pytest.raises(LLMSchemaError) as caught:
        generate(FakeLLMClient(["JSON 아님"]))

    assert caught.value.input_tokens == 100
    assert caught.value.cost_usd == 0.001


def test_transient_errors_back_off_exponentially_then_succeed():
    client, fake, delays = retrying([LLMTransientError("x"), LLMTransientError("x"), GOOD])

    result = generate(client)

    assert result.parsed.name == "a"
    assert delays == [1.0, 2.0]
    assert len(fake.calls) == 3


def test_transient_errors_stop_after_three_retries():
    client, fake, delays = retrying([LLMTransientError(str(i)) for i in range(5)])

    with pytest.raises(LLMTransientError, match="3"):
        generate(client)

    assert len(fake.calls) == 4
    assert delays == [1.0, 2.0, 4.0]


def test_retry_after_is_respected_when_longer():
    client, _, delays = retrying(
        [LLMTransientError("x", retry_after=30.0), LLMTransientError("x", retry_after=0.5), GOOD]
    )

    generate(client)

    assert delays == [30.0, 2.0]


def test_schema_failure_is_retried_once():
    client, fake, delays = retrying(["JSON 아님", GOOD])

    assert generate(client).parsed.count == 1
    assert len(fake.calls) == 2
    assert delays == []


def test_schema_failure_fails_after_one_retry():
    client, fake, _ = retrying(["JSON 아님", '{"name": 1}', GOOD])

    with pytest.raises(LLMSchemaError):
        generate(client)

    assert len(fake.calls) == 2


@pytest.mark.parametrize(
    "error",
    [LLMError("인증 실패"), LLMRefusalError("거절"), LLMTruncatedError("잘림")],
)
def test_permanent_errors_are_not_retried(error):
    client, fake, delays = retrying([error, GOOD])

    with pytest.raises(type(error)):
        generate(client)

    assert len(fake.calls) == 1
    assert delays == []
