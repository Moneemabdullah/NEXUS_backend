"""ASGI entrypoint (`app.main:app`) for Vercel and uvicorn.

Building `app` here reads Settings (environment and .env) at import time. Tests import
`create_app` from `app.factory` instead so a bad local .env never breaks the suite.
"""

from app.factory import create_app

app = create_app()

__all__ = ["app", "create_app"]
