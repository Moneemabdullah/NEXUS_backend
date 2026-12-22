"""Versioned API (/api/v1). Feature routers are mounted here as each phase lands."""

from fastapi import APIRouter

from app.api.v1.agent import router as agent_router
from app.api.v1.approvals import router as approvals_router
from app.api.v1.automation import router as automation_router
from app.api.v1.calendar import router as calendar_router
from app.api.v1.classroom import router as classroom_router
from app.api.v1.context import router as context_router
from app.api.v1.conversations import router as conversations_router
from app.api.v1.documents import router as documents_router
from app.api.v1.gmail import router as gmail_router
from app.api.v1.google_integration import router as google_integration_router
from app.api.v1.google_sync import router as google_sync_router
from app.api.v1.notifications import router as notifications_router
from app.api.v1.planning import router as planning_router
from app.api.v1.reminders import router as reminders_router
from app.api.v1.reports import router as reports_router
from app.api.v1.schedule import router as schedule_router
from app.api.v1.tasks import router as tasks_router
from app.api.v1.telegram_integration import router as telegram_integration_router
from app.api.v1.telegram_webhook import router as telegram_webhook_router
from app.api.v1.weather import router as weather_router

api_router = APIRouter()
api_router.include_router(conversations_router)
api_router.include_router(agent_router)
api_router.include_router(approvals_router)
api_router.include_router(telegram_webhook_router)
api_router.include_router(notifications_router)
api_router.include_router(telegram_integration_router)
api_router.include_router(google_integration_router)
api_router.include_router(calendar_router)
api_router.include_router(classroom_router)
api_router.include_router(context_router)
api_router.include_router(gmail_router)
api_router.include_router(google_sync_router)
api_router.include_router(weather_router)
# Phase 6
api_router.include_router(planning_router)
api_router.include_router(tasks_router)
api_router.include_router(reminders_router)
api_router.include_router(automation_router)
api_router.include_router(reports_router)
api_router.include_router(schedule_router)
api_router.include_router(documents_router)
