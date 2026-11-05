import logging

from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.services.errors import ConflictError, NotFoundError

logger = logging.getLogger(__name__)


def _error_response(status_code: int, message: object) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"data": None, "error": jsonable_encoder(message)},
    )


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(NotFoundError)
    def handle_not_found(_request: Request, exc: NotFoundError) -> JSONResponse:
        return _error_response(status.HTTP_404_NOT_FOUND, str(exc))

    @app.exception_handler(ConflictError)
    def handle_conflict(_request: Request, exc: ConflictError) -> JSONResponse:
        return _error_response(status.HTTP_409_CONFLICT, str(exc))

    @app.exception_handler(Exception)
    def handle_unexpected(_request: Request, exc: Exception) -> JSONResponse:
        # 내부 정보가 나가지 않도록 응답에는 원인을 담지 않고 로그에만 남긴다.
        logger.error("처리되지 않은 오류", exc_info=exc)
        return _error_response(status.HTTP_500_INTERNAL_SERVER_ERROR, "서버 내부 오류입니다")

    @app.exception_handler(HTTPException)
    def handle_http_exception(_request: Request, exc: HTTPException) -> JSONResponse:
        return _error_response(exc.status_code, exc.detail)

    @app.exception_handler(RequestValidationError)
    def handle_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        messages = [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
        return _error_response(status.HTTP_422_UNPROCESSABLE_CONTENT, "; ".join(messages))
