from pydantic import BaseModel


class ApiResponse[T](BaseModel):
    data: T | None = None
    error: str | None = None


class HealthData(BaseModel):
    status: str
    env: str
