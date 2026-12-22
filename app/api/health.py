"""Liveness endpoint. Reports only what this process knows; no dependency checks yet."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends

from app.core.config import APP_VERSION, Settings, get_app_settings
from app.schemas.health import HealthResponse

router = APIRouter(tags=["system"])


@router.get("/health", response_model=HealthResponse, summary="Service liveness")
async def health(settings: Annotated[Settings, Depends(get_app_settings)]) -> HealthResponse:
    return HealthResponse(
        status="ok",
        service=settings.app_name,
        version=APP_VERSION,
        environment=settings.environment,
        timestamp=datetime.now(UTC),
    )
