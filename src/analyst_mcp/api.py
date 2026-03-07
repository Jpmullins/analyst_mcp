from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .config import Settings
from .mcp_server import build_mcp_server
from .services import AnalystService


def _extract_api_key(request: Request) -> str | None:
    bearer = request.headers.get("authorization", "")
    if bearer.lower().startswith("bearer "):
        return bearer.split(" ", 1)[1].strip()
    return request.headers.get("x-api-key")


def create_app() -> FastAPI:
    settings = Settings()
    service = AnalystService(settings)
    mcp = build_mcp_server(service)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.service = service
        await service.initialize()
        yield
        await service.close()

    app = FastAPI(title="analyst-mcp", lifespan=lifespan)
    app.state.settings = settings
    app.state.service = service

    @app.middleware("http")
    async def api_key_guard(request: Request, call_next):
        if request.url.path.startswith(settings.mcp_path):
            expected = settings.api_key.get_secret_value()
            supplied = _extract_api_key(request)
            if supplied != expected:
                return JSONResponse(status_code=401, content={"detail": "invalid_api_key"})
        return await call_next(request)

    @app.get("/")
    async def root():
        settings: Settings = app.state.settings
        return {
            "service": settings.service_name,
            "mcp_path": settings.mcp_path,
            "timezone": settings.timezone,
            "providers": ["arxiv", "openalex", "semantic_scholar"],
        }

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/providers")
    async def providers():
        service: AnalystService = app.state.service
        return {
            "providers": [
                {"name": provider.source_name, "rate_limit": provider.rate_limit.note}
                for provider in service.providers.providers.values()
            ]
        }

    app.mount(settings.mcp_path, mcp.streamable_http_app())
    return app
