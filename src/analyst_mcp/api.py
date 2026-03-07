from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import Settings
from .mcp_server import build_mcp_server
from .services import AnalystService

STATIC_DIR = Path(__file__).parent / "static"


def _extract_api_key(request: Request) -> str | None:
    bearer = request.headers.get("authorization", "")
    if bearer.lower().startswith("bearer "):
        return bearer.split(" ", 1)[1].strip()
    return request.headers.get("x-api-key") or request.query_params.get("api_key")


def _artifact_payload(identifier: str, artifact: dict[str, str]) -> dict[str, str]:
    return {
        "kind": artifact["kind"],
        "label": artifact["label"],
        "suffix": artifact["suffix"],
        "path": artifact["path"],
        "mime_type": artifact["mime_type"],
        "view_url": f"/ui/api/papers/{identifier}/artifact?suffix={artifact['suffix']}",
    }


class SearchRequest(BaseModel):
    query: str
    sources: list[str] | None = None
    date_from: str | None = None
    date_to: str | None = None
    limit: int = Field(default=10, ge=1, le=50)


class CollectRequest(SearchRequest):
    preferred_formats: list[str] = Field(default_factory=lambda: ["pdf"])


class DownloadRequest(BaseModel):
    preferred_formats: list[str] = Field(default_factory=lambda: ["pdf"])


class ChatRequest(BaseModel):
    question: str
    collections: list[str] | None = None
    limit: int = Field(default=6, ge=1, le=20)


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
        if request.url.path.startswith(settings.mcp_path) or request.url.path.startswith("/ui/api"):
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

    @app.get("/ui")
    async def ui_index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/ui/api/config")
    async def ui_config():
        service: AnalystService = app.state.service
        return {
            "service": settings.service_name,
            "providers": service.providers.provider_names(),
            "default_preferred_formats": ["pdf"],
            "default_query_limit": settings.default_result_limit,
        }

    @app.get("/ui/api/papers")
    async def ui_list_papers(
        query: str | None = None,
        provider: str | None = None,
        limit: int = Query(default=20, ge=1, le=100),
    ):
        service: AnalystService = app.state.service
        papers = await service.list_papers(query=query, provider=provider, limit=limit)
        return {"papers": [paper.model_dump(mode="json") for paper in papers], "count": len(papers)}

    @app.post("/ui/api/search")
    async def ui_search(payload: SearchRequest):
        service: AnalystService = app.state.service
        result = await service.search_literature(
            query=payload.query,
            sources=payload.sources,
            date_from=payload.date_from,
            date_to=payload.date_to,
            limit=payload.limit,
        )
        return result.model_dump(mode="json")

    @app.post("/ui/api/collect")
    async def ui_collect(payload: CollectRequest):
        service: AnalystService = app.state.service
        try:
            result = await service.collect_articles(
                query=payload.query,
                sources=payload.sources,
                date_from=payload.date_from,
                date_to=payload.date_to,
                limit=payload.limit,
                preferred_formats=payload.preferred_formats,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return result.model_dump(mode="json")

    @app.post("/ui/api/chat")
    async def ui_chat(payload: ChatRequest):
        service: AnalystService = app.state.service
        try:
            response = await service.rag_query(payload.question, collections=payload.collections, limit=payload.limit)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        source_papers = []
        seen_ids: set[str] = set()
        for chunk in response.supporting_chunks:
            if chunk.canonical_id in seen_ids:
                continue
            seen_ids.add(chunk.canonical_id)
            paper = await service.get_paper(chunk.canonical_id)
            if paper is not None:
                source_papers.append(paper.model_dump(mode="json"))
        return {
            **response.model_dump(mode="json"),
            "source_papers": source_papers,
        }

    @app.get("/ui/api/papers/{identifier}")
    async def ui_get_paper(
        identifier: str,
        include_graph: bool = True,
        graph_limit: int = Query(default=40, ge=1, le=200),
    ):
        service: AnalystService = app.state.service
        paper = await service.get_paper(identifier)
        if paper is None:
            raise HTTPException(status_code=404, detail="paper_not_found")
        artifacts = await service.downloads.available_artifacts(paper)
        payload = {
            "paper": paper.model_dump(mode="json"),
            "artifacts": [_artifact_payload(paper.canonical_id, artifact) for artifact in artifacts],
            "external_links": {
                "paper_url": paper.url,
                "pdf_url": paper.pdf_url,
                "source_urls": paper.source_urls,
            },
        }
        if include_graph:
            payload["graph"] = (await service.graph_lookup([paper.canonical_id], limit=graph_limit)).model_dump(mode="json")
        return payload

    @app.post("/ui/api/papers/{identifier}/download")
    async def ui_download_paper(identifier: str, payload: DownloadRequest):
        service: AnalystService = app.state.service
        try:
            results = await service.download_articles([identifier], payload.preferred_formats)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if not results:
            raise HTTPException(status_code=404, detail="paper_not_found")
        return {"downloads": [result.model_dump(mode="json") for result in results]}

    @app.get("/ui/api/papers/{identifier}/artifact")
    async def ui_paper_artifact(
        identifier: str,
        kind: str = Query(default="any"),
        suffix: str | None = None,
    ):
        service: AnalystService = app.state.service
        paper = await service.get_paper(identifier)
        if paper is None:
            raise HTTPException(status_code=404, detail="paper_not_found")
        try:
            artifact, content = await service.downloads.read_artifact(paper, kind=kind, suffix=suffix)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="artifact_not_found") from exc
        filename = Path(artifact["relative_path"]).name
        return Response(
            content=content,
            media_type=artifact["mime_type"],
            headers={"Content-Disposition": f'inline; filename="{filename}"'},
        )

    app.mount("/ui/assets", StaticFiles(directory=STATIC_DIR), name="ui-assets")
    app.mount(settings.mcp_path, mcp.streamable_http_app())
    return app
