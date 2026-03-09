from __future__ import annotations

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import Response

from .config import UIBackendConfig, UIBackendSettings
from .models import ChatRequest, ConfigResponse
from .service import UIBackendService


def _error_detail(exc: Exception) -> str:
    if isinstance(exc, BaseExceptionGroup):
        parts: list[str] = []
        for child in exc.exceptions:
            if isinstance(child, Exception):
                detail = _error_detail(child)
                if detail:
                    parts.append(detail)
        return "; ".join(dict.fromkeys(parts)) or str(exc)
    return str(exc)


def create_app() -> FastAPI:
    settings = UIBackendSettings()
    service = UIBackendService(settings)
    app = FastAPI(title="analyst-ui-backend")
    app.state.service = service

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/config", response_model=ConfigResponse)
    async def get_config():
        return ConfigResponse(config=service.get_config())

    @app.put("/api/config", response_model=ConfigResponse)
    async def put_config(config: UIBackendConfig):
        return ConfigResponse(config=service.save_config(config))

    @app.post("/api/config/test/mcp")
    async def test_mcp():
        try:
            return (await service.test_mcp()).model_dump(mode="json")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=_error_detail(exc)) from exc

    @app.post("/api/config/test/llm")
    async def test_llm():
        try:
            return (await service.test_llm()).model_dump(mode="json")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=_error_detail(exc)) from exc

    @app.post("/api/chat")
    async def chat(payload: ChatRequest):
        try:
            return (await service.chat(payload.messages)).model_dump(mode="json")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=_error_detail(exc)) from exc

    @app.get("/api/capabilities")
    async def get_capabilities():
        try:
            return await service.get_capabilities()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=_error_detail(exc)) from exc

    @app.get("/api/collections")
    async def get_collections():
        try:
            return (await service.get_collections()).model_dump(mode="json")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=_error_detail(exc)) from exc

    @app.post("/api/collections/{name}")
    async def create_collection(name: str, description: str | None = None):
        try:
            return await service.create_collection(name, description=description)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=_error_detail(exc)) from exc

    @app.get("/api/papers/{canonical_id}")
    async def get_paper_detail(canonical_id: str):
        try:
            return await service.get_paper_detail(canonical_id)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=_error_detail(exc)) from exc

    @app.post("/api/papers/{canonical_id}/download")
    async def download_paper(canonical_id: str):
        try:
            return await service.download_paper(canonical_id)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=_error_detail(exc)) from exc

    @app.get("/api/papers/{canonical_id}/artifact")
    async def get_artifact(
        canonical_id: str,
        suffix: str | None = None,
        kind: str = Query(default="any"),
    ):
        try:
            upstream = await service.proxy_artifact(canonical_id, suffix=suffix, kind=kind)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=_error_detail(exc)) from exc
        return Response(
            content=upstream.content,
            media_type=upstream.headers.get("content-type"),
            headers={"Content-Disposition": upstream.headers.get("content-disposition", "inline")},
        )

    return app
