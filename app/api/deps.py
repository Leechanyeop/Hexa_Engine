import secrets
from typing import Annotated

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_session, get_write_session

SessionDep = Annotated[Session, Depends(get_session)]
WriteSessionDep = Annotated[Session, Depends(get_write_session)]


def require_api_key(
    settings: Annotated[Settings, Depends(get_settings)],
    x_api_key: Annotated[str | None, Header()] = None,
) -> None:
    # API_KEY가 설정되지 않은 서버는 모든 요청을 거부한다.
    expected = settings.api_key.get_secret_value() if settings.api_key else None
    if (
        not expected
        or not x_api_key
        or not secrets.compare_digest(x_api_key.encode(), expected.encode())
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "유효한 X-API-Key가 필요합니다")
