"""리뷰(L3): MVP 1-2 LLMClient, 재시도, 호출 기록의 결함.

기준 조항
- docs/design.md 4장 "모든 호출은 AICallLog에 남긴다", 재시도 규칙
- docs/design.md 4장 "max_tokens 잘림은 재시도하지 않는다"
- docs/design.md 10장 MVP 1-2 "모든 호출이 AICallLog에 기록됨"
- docs/decisions.md "5xx도 재시도하고 retry-after가 더 길면 그 값을 따른다"
- docs/decisions.md "실패한 호출도 사용량과 오류를 기록한다"
- config/models.toml "가격이 없는 역할 모델은 시작 시 설정 오류로 처리한다"
"""

import asyncio
import math

import httpx2
import pytest
from sqlalchemy import func, select

from app.ai.anthropic_client import AnthropicClient
from app.ai.client import LLMConfigError, LLMError, LLMTruncatedError, Message, ModelPrice
from app.ai.fake import FakeLLMClient
from app.ai.logged import LoggedLLMClient
from app.ai.openai_client import OpenAIClient
from app.ai.registry import load_model_config
from app.ai.retry import RetryingLLMClient
from app.models import AICallLog, PipelineRun
from app.models.enums import PipelineKind, PipelineStep
from tests.conftest import add_phase

MESSAGES = [Message(role="user", content="목표")]
PRICES = {"test-model": ModelPrice(input=4.0, output=20.0)}
ERROR_BODY = {"type": "error", "error": {"type": "x", "message": "오류"}}


def transport(*args, **kwargs) -> httpx2.AsyncClient:
    def respond(_request):
        return httpx2.Response(*args, **kwargs)

    return httpx2.AsyncClient(transport=httpx2.MockTransport(respond))


def anthropic_client(http_client) -> AnthropicClient:
    return AnthropicClient(
        api_key="k", model="test-model", prices=PRICES, timeout_sec=120, http_client=http_client
    )


def openai_client(http_client) -> OpenAIClient:
    return OpenAIClient(
        api_key="k",
        model="test-model",
        price=PRICES["test-model"],
        timeout_sec=120,
        http_client=http_client,
    )


@pytest.fixture
def run_id(write_session_factory):
    with write_session_factory.begin() as session:
        phase = add_phase(session)
        run = PipelineRun(project_id=phase.project_id, kind=PipelineKind.DESIGN, budget_tokens=1000)
        session.add(run)
    return run.id


def logged(inner, write_session_factory, run_id, tmp_path) -> LoggedLLMClient:
    return LoggedLLMClient(
        inner, write_session_factory, tmp_path / "prompts", run_id=run_id, step=PipelineStep.DRAFT
    )


def log_count(session_factory) -> int:
    with session_factory() as session:
        return session.scalar(select(func.count()).select_from(AICallLog))


@pytest.mark.parametrize("build", [anthropic_client, openai_client])
def test_malformed_success_response_is_logged_as_failed_call(
    build, session_factory, write_session_factory, run_id, tmp_path
):
    """200인데 본문이 JSON이 아니면 LLMError가 아닌 예외가 나와 호출 기록이 빠진다."""
    client = logged(
        build(transport(200, text="<html>bad gateway</html>")),
        write_session_factory,
        run_id,
        tmp_path,
    )

    with pytest.raises(Exception):  # noqa: B017 - 예외 종류가 아니라 기록 여부를 본다
        asyncio.run(client.generate("시스템", MESSAGES))

    assert log_count(session_factory) == 1


def test_cancelled_call_is_logged(session_factory, write_session_factory, run_id, tmp_path):
    """호출 중 취소(예: 파이프라인 타임아웃)되면 이미 보낸 호출인데 AICallLog에 남지 않는다."""

    class Hanging(FakeLLMClient):
        async def generate(self, *args, **kwargs):
            await asyncio.sleep(60)

    client = logged(Hanging(responses=[]), write_session_factory, run_id, tmp_path)

    async def scenario():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(client.generate("시스템", MESSAGES), timeout=0.05)
        # 취소 경로의 기록이 스레드에서 끝날 시간을 준다.
        await asyncio.sleep(0.5)

    asyncio.run(scenario())

    assert log_count(session_factory) == 1


@pytest.mark.parametrize("build", [anthropic_client, openai_client])
def test_server_error_keeps_retry_after(build):
    """결정 기록은 5xx에도 retry-after를 따른다고 정했는데 어댑터가 429에서만 값을 읽는다."""
    client = build(transport(503, json=ERROR_BODY, headers={"retry-after": "30"}))

    with pytest.raises(LLMError) as caught:
        asyncio.run(client.generate("시스템", MESSAGES))

    assert caught.value.retry_after == 30.0


def test_infinite_retry_after_does_not_sleep_forever():
    """retry-after: inf를 그대로 믿어 asyncio.sleep(inf)로 실행이 영원히 멈춘다."""
    delays: list[float] = []

    async def record_sleep(delay: float) -> None:
        delays.append(delay)
        raise asyncio.CancelledError  # 실제로는 여기서 영원히 돌아오지 않는다

    client = RetryingLLMClient(
        anthropic_client(transport(429, json=ERROR_BODY, headers={"retry-after": "inf"})),
        sleep=record_sleep,
    )

    async def scenario():
        try:
            await client.generate("시스템", MESSAGES)
        except (LLMError, asyncio.CancelledError):
            pass

    asyncio.run(scenario())

    assert delays and all(math.isfinite(delay) for delay in delays)


def test_context_window_stop_is_reported_as_truncation():
    """stop_reason=model_context_window_exceeded는 잘린 응답인데 정상 결과로 돌아온다."""
    body = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "test-model",
        "content": [{"type": "text", "text": "중간에 잘린 설"}],
        "stop_reason": "model_context_window_exceeded",
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    client = anthropic_client(transport(200, json=body))

    with pytest.raises(LLMTruncatedError):
        asyncio.run(client.generate("시스템", MESSAGES))


@pytest.mark.parametrize(
    "content",
    [
        '[roles]\ndesigner = "anthropic/m"\n[prices.m]\ninput = 1.0\n',
        "[roles]\ndesigner = 1\n",
        '[roles]\ndesigner = "anthropic/m"\n[prices.m]\ninput = "무료"\noutput = 1.0\n',
    ],
    ids=["price_missing_output", "role_not_string", "price_not_number"],
)
def test_broken_model_config_raises_config_error(tmp_path, content):
    """잘못된 설정이 LLMConfigError가 아니라 KeyError·AttributeError가 되거나 그대로 통과한다."""
    path = tmp_path / "models.toml"
    path.write_text(content)

    with pytest.raises(LLMConfigError):
        load_model_config(path)
