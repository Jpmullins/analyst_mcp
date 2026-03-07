from __future__ import annotations

import asyncio
import io
import json
import tarfile
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from analyst_mcp.api import create_app
from analyst_mcp.bulk_ingest import ArxivArchiveEntry, ArxivBulkIngester
from analyst_mcp.config import Settings
from analyst_mcp.models import ChunkRecord, DownloadResult, PaperRecord, RagResponse
from analyst_mcp.providers import extract_tar_member
from analyst_mcp.services import AnalystService, LiteLLMService, RagIndexService
from analyst_mcp.vector_index import EmbeddingService, LocalChunkIndex


class FakeS3ObjectStore:
    def __init__(self, bucket: str) -> None:
        self.bucket = bucket
        self.objects: dict[str, bytes] = {}

    async def put_bytes(self, relative_path: str, content: bytes) -> str:
        self.objects[relative_path] = content
        return f"s3://{self.bucket}/{relative_path}"

    async def read_bytes(self, relative_path: str) -> bytes:
        return self.objects[relative_path]


@pytest.mark.asyncio
@respx.mock
async def test_search_literature_normalizes_openalex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANALYST_MCP_STORAGE_ROOT", str(tmp_path / "articles"))
    monkeypatch.setenv("ANALYST_MCP_INDEX_ROOT", str(tmp_path / "indexes"))
    monkeypatch.setenv("ANALYST_MCP_RAW_ROOT", str(tmp_path / "raw"))
    service = AnalystService(Settings())
    route = respx.get("https://api.openalex.org/works").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "https://openalex.org/W1",
                        "doi": "https://doi.org/10.1000/test",
                        "display_name": "Analyst Paper",
                        "publication_date": "2025-12-31",
                        "authorships": [{"author": {"display_name": "Jane Doe"}, "institutions": []}],
                        "concepts": [{"display_name": "Intelligence analysis"}],
                        "cited_by_count": 12,
                        "referenced_works_count": 4,
                        "open_access": {"is_oa": True, "oa_url": "https://example.org/paper.pdf"},
                    }
                ]
            },
        )
    )
    respx.get("https://export.arxiv.org/api/query").mock(return_value=httpx.Response(200, text="<feed xmlns='http://www.w3.org/2005/Atom'></feed>"))
    respx.get("https://api.semanticscholar.org/graph/v1/paper/search").mock(return_value=httpx.Response(200, json={"data": []}))
    try:
        response = await service.search_literature("analyst", ["openalex", "arxiv", "semantic_scholar"], None, None, 10)
    finally:
        await service.close()
    assert route.called
    assert response.results[0].title == "Analyst Paper"
    assert response.results[0].doi == "10.1000/test"


@pytest.mark.asyncio
@respx.mock
async def test_download_and_index_pdf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANALYST_MCP_STORAGE_ROOT", str(tmp_path / "articles"))
    monkeypatch.setenv("ANALYST_MCP_INDEX_ROOT", str(tmp_path / "indexes"))
    monkeypatch.setenv("ANALYST_MCP_RAW_ROOT", str(tmp_path / "raw"))
    service = AnalystService(Settings())
    paper = PaperRecord(
        canonical_id="paper:test",
        provider="openalex",
        source_id="W1",
        title="Downloaded Paper",
        pdf_url="https://example.org/paper.pdf",
        source_urls=["https://example.org/paper.pdf"],
    )
    await service.repository.save_paper(paper)
    respx.get("https://example.org/paper.pdf").mock(return_value=httpx.Response(200, content=b"plain text content for indexing", headers={"content-type": "text/plain"}))
    try:
        results = await service.download_articles([paper.canonical_id], ["pdf"])
    finally:
        await service.close()
    assert results[0].bytes_written > 0
    assert Path(results[0].extracted_text_path).exists()
    assert await service.chunk_index.read_chunks()


@pytest.mark.asyncio
@respx.mock
async def test_collect_articles_searches_then_downloads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANALYST_MCP_STORAGE_ROOT", str(tmp_path / "articles"))
    monkeypatch.setenv("ANALYST_MCP_INDEX_ROOT", str(tmp_path / "indexes"))
    monkeypatch.setenv("ANALYST_MCP_RAW_ROOT", str(tmp_path / "raw"))
    service = AnalystService(Settings())
    respx.get("https://api.openalex.org/works").mock(
        return_value=httpx.Response(
            200,
            json={
                "meta": {"next_cursor": None},
                "results": [
                    {
                        "id": "https://openalex.org/W1",
                        "doi": "https://doi.org/10.1000/test",
                        "display_name": "Embodied AI Systems",
                        "publication_date": "2025-08-11",
                        "authorships": [],
                        "concepts": [{"display_name": "Embodied AI"}],
                        "cited_by_count": 2,
                        "referenced_works_count": 1,
                        "open_access": {"is_oa": True, "oa_url": "https://example.org/embodied.pdf"},
                        "referenced_works": ["https://openalex.org/W2"],
                    }
                ],
            },
        )
    )
    respx.get("https://example.org/embodied.pdf").mock(
        return_value=httpx.Response(200, content=b"embodied ai uas text", headers={"content-type": "text/plain"})
    )
    try:
        result = await service.collect_articles(
            query="embodied ai",
            sources=["openalex"],
            date_from="2025-01-01",
            date_to="2025-12-31",
            limit=5,
            preferred_formats=["pdf"],
        )
    finally:
        await service.close()
    assert result.searched == 1
    assert len(result.downloaded) == 1
    assert result.skipped_ids == []


@pytest.mark.asyncio
@respx.mock
async def test_rejects_html_landing_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANALYST_MCP_STORAGE_ROOT", str(tmp_path / "articles"))
    monkeypatch.setenv("ANALYST_MCP_INDEX_ROOT", str(tmp_path / "indexes"))
    monkeypatch.setenv("ANALYST_MCP_RAW_ROOT", str(tmp_path / "raw"))
    service = AnalystService(Settings())
    paper = PaperRecord(
        canonical_id="paper:html",
        provider="openalex",
        source_id="WHTML",
        title="Landing Page Only",
        source_urls=["https://openalex.org/WHTML"],
    )
    respx.get("https://openalex.org/WHTML").mock(
        return_value=httpx.Response(200, text="<html><head><title>OpenAlex</title></head><body>landing page</body></html>", headers={"content-type": "text/html; charset=UTF-8"})
    )
    try:
        with pytest.raises(ValueError):
            await service.downloads.download_paper(paper, ["source"])
    finally:
        await service.close()


def test_extract_tar_member(tmp_path: Path) -> None:
    archive_path = tmp_path / "sample.tar"
    with tarfile.open(archive_path, "w") as archive:
        payload = b"important content"
        info = tarfile.TarInfo(name="nested/file.txt")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    destination = extract_tar_member(archive_path, "nested/file.txt", tmp_path / "out" / "file.txt")
    assert destination.read_text() == "important content"


@pytest.mark.asyncio
async def test_rag_indexes_s3_backed_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANALYST_MCP_STORAGE_ROOT", str(tmp_path / "articles"))
    monkeypatch.setenv("ANALYST_MCP_INDEX_ROOT", str(tmp_path / "indexes"))
    monkeypatch.setenv("ANALYST_MCP_RAW_ROOT", str(tmp_path / "raw"))
    monkeypatch.setenv("ANALYST_MCP_S3_BUCKET", "analyst-mcp")
    settings = Settings()
    object_store = FakeS3ObjectStore("analyst-mcp")
    object_store.objects["openalex/W1/W1.pdf"] = b"embodied ai systems and uas autonomy"
    chunk_index = LocalChunkIndex(settings)
    rag = RagIndexService(
        settings,
        repository=None,
        llm=LiteLLMService(settings),
        embedder=EmbeddingService(settings),
        chunk_index=chunk_index,
        object_store=object_store,
    )

    result = await rag.index_download(
        DownloadResult(
            canonical_id="paper:test",
            provider="openalex",
            path="s3://analyst-mcp/openalex/W1/W1.pdf",
            bytes_written=35,
        )
    )

    assert result.extracted_text_path == "s3://analyst-mcp/openalex/W1/W1.txt"
    assert object_store.objects["openalex/W1/W1.txt"] == b"embodied ai systems and uas autonomy"
    assert await chunk_index.read_chunks()


@pytest.mark.asyncio
async def test_rag_strips_nul_bytes_before_indexing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANALYST_MCP_STORAGE_ROOT", str(tmp_path / "articles"))
    monkeypatch.setenv("ANALYST_MCP_INDEX_ROOT", str(tmp_path / "indexes"))
    monkeypatch.setenv("ANALYST_MCP_RAW_ROOT", str(tmp_path / "raw"))
    settings = Settings()
    chunk_index = LocalChunkIndex(settings)
    rag = RagIndexService(
        settings,
        repository=None,
        llm=LiteLLMService(settings),
        embedder=EmbeddingService(settings),
        chunk_index=chunk_index,
        object_store=FakeS3ObjectStore("analyst-mcp"),
    )

    artifact_path = tmp_path / "articles" / "openalex" / "Wnul" / "Wnul.bin"
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_path.write_bytes(b"abc\x00def ghi")

    result = await rag.index_download(
        DownloadResult(
            canonical_id="paper:nul",
            provider="openalex",
            path=str(artifact_path),
            bytes_written=11,
        )
    )

    assert result.extracted_text_path is not None
    chunks = await chunk_index.read_chunks()
    assert len(chunks) == 1
    assert "\x00" not in chunks[0].text


@pytest.mark.asyncio
async def test_arxiv_bulk_extraction_uses_object_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANALYST_MCP_STORAGE_ROOT", str(tmp_path / "articles"))
    monkeypatch.setenv("ANALYST_MCP_INDEX_ROOT", str(tmp_path / "indexes"))
    monkeypatch.setenv("ANALYST_MCP_RAW_ROOT", str(tmp_path / "raw"))
    monkeypatch.setenv("ANALYST_MCP_S3_BUCKET", "analyst-mcp")
    settings = Settings()
    object_store = FakeS3ObjectStore("analyst-mcp")
    ingester = ArxivBulkIngester(settings, object_store)

    archive_path = tmp_path / "sample.tar"
    with tarfile.open(archive_path, "w") as archive:
        payload = b"bulk archive member"
        info = tarfile.TarInfo(name="2401.01234v1.pdf")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))

    saved = await ingester._extract_identifier_members(archive_path, "2401.01234", "pdf")

    assert saved == ["s3://analyst-mcp/arxiv/2401.01234/2401.01234v1.pdf"]
    assert object_store.objects["arxiv/2401.01234/2401.01234v1.pdf"] == b"bulk archive member"


@pytest.mark.asyncio
async def test_arxiv_bootstrap_inventory_serializes_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANALYST_MCP_STORAGE_ROOT", str(tmp_path / "articles"))
    monkeypatch.setenv("ANALYST_MCP_INDEX_ROOT", str(tmp_path / "indexes"))
    monkeypatch.setenv("ANALYST_MCP_RAW_ROOT", str(tmp_path / "raw"))
    settings = Settings()
    object_store = FakeS3ObjectStore("analyst-mcp")
    ingester = ArxivBulkIngester(settings, object_store)
    ingester._fetch_manifest = lambda kind: asyncio.sleep(0, result=[  # type: ignore[method-assign]
        ArxivArchiveEntry(
            filename="src/arXiv_src_001.tar",
            first_item="2401.00001",
            last_item="2401.99999",
            size=123,
            yymm="2401",
            timestamp="2026-03-07T00:00:00Z",
        )
    ])

    result = await ingester.bootstrap_inventory("src")

    assert result == {"provider": "arxiv", "kind": "src", "archives_indexed": 1}
    payload = json.loads((tmp_path / "raw" / "bulk_checkpoints.json").read_text())
    assert payload["manifests"]["arxiv_src"][0]["filename"] == "src/arXiv_src_001.tar"


def test_api_key_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_API_KEY", "secret")
    monkeypatch.setenv("ANALYST_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANALYST_MCP_STORAGE_ROOT", str(tmp_path / "articles"))
    monkeypatch.setenv("ANALYST_MCP_INDEX_ROOT", str(tmp_path / "indexes"))
    monkeypatch.setenv("ANALYST_MCP_RAW_ROOT", str(tmp_path / "raw"))
    app = create_app()
    client = TestClient(app)
    assert client.get("/health").status_code == 200
    assert client.post("/mcp", json={}).status_code == 401


def test_ui_lists_stored_papers_with_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_API_KEY", "secret")
    monkeypatch.setenv("ANALYST_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANALYST_MCP_STORAGE_ROOT", str(tmp_path / "articles"))
    monkeypatch.setenv("ANALYST_MCP_INDEX_ROOT", str(tmp_path / "indexes"))
    monkeypatch.setenv("ANALYST_MCP_RAW_ROOT", str(tmp_path / "raw"))
    app = create_app()

    with TestClient(app) as client:
        asyncio.run(
            app.state.service.repository.save_paper(
                PaperRecord(
                    canonical_id="paper:ui",
                    provider="arxiv",
                    source_id="2401.00001",
                    title="UI Test Paper",
                    abstract="Visualization and retrieval workflow.",
                )
            )
        )

        assert client.get("/ui").status_code == 200
        assert client.get("/ui/api/papers").status_code == 401

        response = client.get("/ui/api/papers", headers={"x-api-key": "secret"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["papers"][0]["title"] == "UI Test Paper"


def test_ui_paper_detail_and_artifact_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_API_KEY", "secret")
    monkeypatch.setenv("ANALYST_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANALYST_MCP_STORAGE_ROOT", str(tmp_path / "articles"))
    monkeypatch.setenv("ANALYST_MCP_INDEX_ROOT", str(tmp_path / "indexes"))
    monkeypatch.setenv("ANALYST_MCP_RAW_ROOT", str(tmp_path / "raw"))
    app = create_app()

    with TestClient(app) as client:
        asyncio.run(
            app.state.service.repository.save_paper(
                PaperRecord(
                    canonical_id="paper:artifact",
                    provider="openalex",
                    source_id="W42",
                    title="Artifact Ready Paper",
                    abstract="Stored pdf and extracted text.",
                )
            )
        )
        artifact_dir = tmp_path / "articles" / "openalex" / "W42"
        artifact_dir.mkdir(parents=True, exist_ok=True)
        (artifact_dir / "W42.pdf").write_bytes(b"%PDF-1.4 test pdf")
        (artifact_dir / "W42.txt").write_text("stored extracted text")

        detail = client.get("/ui/api/papers/paper:artifact", headers={"x-api-key": "secret"})
        pdf = client.get("/ui/api/papers/paper:artifact/artifact?suffix=.pdf&api_key=secret")
        text = client.get("/ui/api/papers/paper:artifact/artifact?suffix=.txt&api_key=secret")

    assert detail.status_code == 200
    payload = detail.json()
    assert payload["artifacts"][0]["view_url"].startswith("/ui/api/papers/paper:artifact/artifact")
    assert pdf.status_code == 200
    assert pdf.headers["content-type"].startswith("application/pdf")
    assert pdf.content == b"%PDF-1.4 test pdf"
    assert text.text == "stored extracted text"


def test_ui_chat_exposes_supporting_papers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_API_KEY", "secret")
    monkeypatch.setenv("ANALYST_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANALYST_MCP_STORAGE_ROOT", str(tmp_path / "articles"))
    monkeypatch.setenv("ANALYST_MCP_INDEX_ROOT", str(tmp_path / "indexes"))
    monkeypatch.setenv("ANALYST_MCP_RAW_ROOT", str(tmp_path / "raw"))
    app = create_app()

    async def fake_rag_query(question: str, collections: list[str] | None = None, limit: int = 6) -> RagResponse:
        return RagResponse(
            answer=f"Answer for: {question}",
            current_date="2026-03-07",
            supporting_chunks=[
                ChunkRecord(
                    chunk_id="paper:chat:0",
                    canonical_id="paper:chat",
                    text="Grounding passage",
                    score=0.91,
                    metadata={},
                )
            ],
        )

    with TestClient(app) as client:
        asyncio.run(
            app.state.service.repository.save_paper(
                PaperRecord(
                    canonical_id="paper:chat",
                    provider="arxiv",
                    source_id="2401.00002",
                    title="Chat Source Paper",
                    abstract="Used as a citation in the chat response.",
                )
            )
        )
        monkeypatch.setattr(app.state.service, "rag_query", fake_rag_query)

        response = client.post(
            "/ui/api/chat",
            headers={"x-api-key": "secret"},
            json={"question": "What is indexed?"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["answer"] == "Answer for: What is indexed?"
    assert payload["source_papers"][0]["title"] == "Chat Source Paper"


@pytest.mark.asyncio
async def test_llm_answer_raises_when_completion_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_LITELLM_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("ANALYST_MCP_LITELLM_CHAT_MODEL", "bedrock/fake")
    settings = Settings()
    llm = LiteLLMService(settings)

    async def explode(*args, **kwargs):
        raise RuntimeError("upstream unavailable")

    monkeypatch.setattr("analyst_mcp.services.acompletion", explode)

    with pytest.raises(RuntimeError, match="upstream unavailable"):
        await llm.answer(
            "What is this?",
            [ChunkRecord(chunk_id="c1", canonical_id="paper:x", text="grounded passage", score=0.9, metadata={})],
            "2026-03-07",
        )


def test_ui_chat_returns_actual_error_detail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_API_KEY", "secret")
    monkeypatch.setenv("ANALYST_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ANALYST_MCP_STORAGE_ROOT", str(tmp_path / "articles"))
    monkeypatch.setenv("ANALYST_MCP_INDEX_ROOT", str(tmp_path / "indexes"))
    monkeypatch.setenv("ANALYST_MCP_RAW_ROOT", str(tmp_path / "raw"))
    app = create_app()

    async def fake_rag_query(question: str, collections: list[str] | None = None, limit: int = 6) -> RagResponse:
        raise RuntimeError("upstream model failed")

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.service, "rag_query", fake_rag_query)
        response = client.post(
            "/ui/api/chat",
            headers={"x-api-key": "secret"},
            json={"question": "What is indexed?"},
        )

    assert response.status_code == 502
    assert response.json()["detail"] == "upstream model failed"
