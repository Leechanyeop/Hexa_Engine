from fastapi import FastAPI

from app.api.errors import register_error_handlers
from app.api.v1 import system, tasks


def create_app() -> FastAPI:
    app = FastAPI(title="AOS")
    register_error_handlers(app)
    app.include_router(system.router, prefix="/api/v1")
    app.include_router(tasks.router, prefix="/api/v1")
    return app


app = create_app()
