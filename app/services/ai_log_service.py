from sqlalchemy.orm import Session

from app.models import AICallLog
from app.models.enums import PipelineStep


def record_call(
    session: Session,
    *,
    run_id: str,
    agent_run_id: str | None,
    step: PipelineStep,
    attempt: int,
    provider: str,
    model: str,
    prompt_hash: str,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
    latency_ms: int | None,
    error: str | None,
) -> AICallLog:
    call = AICallLog(
        run_id=run_id,
        agent_run_id=agent_run_id,
        step=step,
        attempt=attempt,
        provider=provider,
        model=model,
        prompt_hash=prompt_hash,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
        latency_ms=latency_ms,
        error=error,
    )
    session.add(call)
    session.flush()
    return call
