import asyncio
import time
from pathlib import Path

from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from app.ai.client import (
    AttemptUsage,
    LLMClient,
    LLMError,
    LLMResult,
    Message,
    attempt_scope,
    next_attempt,
)
from app.ai.prompt_log import save_prompt
from app.models.enums import PipelineStep
from app.services import ai_log_service

# 서버 측 fallback에서 다음 모델로 넘어간 시도의 error 값.
FALLBACK_ATTEMPT_ERROR = "fallback: 다음 모델로 전환"


class LoggedLLMClient:
    """시도 한 번마다 AICallLog 한 행을 남긴다. 실패한 시도도 기록한다.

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
        with attempt_scope():
            return await self._generate(system, messages, response_schema, max_tokens)

    async def _generate(
        self,
        system: str,
        messages: list[Message],
        response_schema: type[BaseModel] | None,
        max_tokens: int,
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
            final = AttemptUsage(
                exc.model or self.model, exc.input_tokens, exc.output_tokens, exc.cost_usd
            )
            await self._record(
                prompt_hash, started, exc.attempts or (final,), f"{type(exc).__name__}: {exc}"
            )
            raise
        except asyncio.CancelledError:
            # 이미 보낸 호출이므로 취소돼도 남긴다. 사용량은 응답을 못 받아 알 수 없다.
            await asyncio.shield(
                self._record(prompt_hash, started, (self._no_response(),), "cancelled")
            )
            raise
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            await self._record(prompt_hash, started, (self._no_response(),), error)
            raise
        final = AttemptUsage(
            result.model, result.input_tokens, result.output_tokens, result.cost_usd
        )
        await self._record(prompt_hash, started, result.attempts or (final,), None)
        return result

    def _no_response(self) -> AttemptUsage:
        return AttemptUsage(self.model, 0, 0, 0.0)

    async def _record(
        self,
        prompt_hash: str,
        started: float,
        attempts: tuple[AttemptUsage, ...],
        final_error: str | None,
    ) -> None:
        """시도마다 한 행. 지연은 마지막 시도에만 남긴다. 서버 안의 시도별 지연은 알 수 없다."""
        latency_ms = int((time.perf_counter() - started) * 1000)
        numbers = [next_attempt() for _ in attempts]

        def write() -> None:
            with self._write_session_factory.begin() as session:
                for index, (number, attempt) in enumerate(zip(numbers, attempts, strict=True)):
                    is_last = index == len(attempts) - 1
                    ai_log_service.record_call(
                        session,
                        run_id=self._run_id,
                        agent_run_id=self._agent_run_id,
                        step=self._step,
                        attempt=number,
                        provider=self.provider,
                        model=attempt.model,
                        prompt_hash=prompt_hash,
                        input_tokens=attempt.input_tokens,
                        output_tokens=attempt.output_tokens,
                        cost_usd=attempt.cost_usd,
                        latency_ms=latency_ms if is_last else None,
                        error=final_error if is_last else FALLBACK_ATTEMPT_ERROR,
                    )

        await asyncio.to_thread(write)
