import asyncio
import time
from pathlib import Path

from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from app.ai.client import LLMClient, LLMError, LLMResult, Message
from app.ai.prompt_log import save_prompt
from app.models.enums import PipelineStep
from app.services import ai_log_service


class LoggedLLMClient:
    """실제 호출 한 번마다 AICallLog 한 건을 남긴다. 실패한 호출도 기록한다.

    호출이 끝난 뒤 짧은 트랜잭션으로 기록하므로 LLM 호출 중에는 DB 트랜잭션이 열려 있지 않다.
    """

    def __init__(
        self,
        inner: LLMClient,
        write_session_factory: sessionmaker[Session],
        prompt_log_dir: Path,
        *,
        run_id: str,
        step: PipelineStep,
        agent_run_id: str | None = None,
    ) -> None:
        self._inner = inner
        self._write_session_factory = write_session_factory
        self._prompt_log_dir = prompt_log_dir
        self._run_id = run_id
        self._step = step
        self._agent_run_id = agent_run_id
        self.provider = inner.provider
        self.model = inner.model

    async def generate(
        self,
        system: str,
        messages: list[Message],
        response_schema: type[BaseModel] | None = None,
        max_tokens: int = 4000,
    ) -> LLMResult:
        prompt_hash = await asyncio.to_thread(
            save_prompt,
            self._prompt_log_dir,
            provider=self.provider,
            model=self.model,
            system=system,
            messages=messages,
            response_schema=response_schema,
            max_tokens=max_tokens,
        )
        started = time.perf_counter()
        try:
            result = await self._inner.generate(system, messages, response_schema, max_tokens)
        except LLMError as exc:
            await self._record(
                prompt_hash,
                started,
                model=exc.model or self.model,
                input_tokens=exc.input_tokens,
                output_tokens=exc.output_tokens,
                cost_usd=exc.cost_usd,
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        await self._record(
            prompt_hash,
            started,
            model=result.model,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=result.cost_usd,
            error=None,
        )
        return result

    async def _record(self, prompt_hash: str, started: float, **fields) -> None:
        latency_ms = int((time.perf_counter() - started) * 1000)

        def write() -> None:
            with self._write_session_factory.begin() as session:
                ai_log_service.record_call(
                    session,
                    run_id=self._run_id,
                    agent_run_id=self._agent_run_id,
                    step=self._step,
                    provider=self.provider,
                    prompt_hash=prompt_hash,
                    latency_ms=latency_ms,
                    **fields,
                )

        await asyncio.to_thread(write)
