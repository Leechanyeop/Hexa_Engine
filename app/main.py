from fastapi import FastAPI

from app.api.v1 import system


def create_app() -> FastAPI:
    app = FastAPI(title="AOS")
    app.include_router(system.router, prefix="/api/v1")
    return app


app = create_app()
