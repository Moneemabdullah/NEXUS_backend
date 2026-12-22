"""Versioned API (/api/v1). Feature routers are mounted here as each phase lands."""

from fastapi import APIRouter

from app.api.v1.agent import router as agent_router
from app.api.v1.approvals import router as approvals_router
from app.api.v1.conversations import router as conversations_router
from app.api.v1.notifications import router as notifications_router
from app.api.v1.telegram_integration import router as telegram_integration_router
from app.api.v1.telegram_webhook import router as telegram_webhook_router

api_router = APIRouter()
api_router.include_router(conversations_router)
api_router.include_router(agent_router)
api_router.include_router(approvals_router)
api_router.include_router(telegram_webhook_router)
api_router.include_router(notifications_router)
api_router.include_router(telegram_integration_router)
