from typing import Annotated

from fastapi import APIRouter, Depends

from app.config import Settings, get_settings
from app.schemas.api import ApiResponse, HealthData

router = APIRouter(tags=["system"])


@router.get("/health")
def health(settings: Annotated[Settings, Depends(get_settings)]) -> ApiResponse[HealthData]:
    return ApiResponse(data=HealthData(status="ok", env=settings.app_env))
