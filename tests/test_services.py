from __future__ import annotations

import io
import tarfile
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from analyst_mcp.api import create_app
from analyst_mcp.config import Settings
from analyst_mcp.models import PaperRecord
from analyst_mcp.providers import extract_tar_member
from analyst_mcp.services import AnalystService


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


def test_extract_tar_member(tmp_path: Path) -> None:
    archive_path = tmp_path / "sample.tar"
    with tarfile.open(archive_path, "w") as archive:
        payload = b"important content"
        info = tarfile.TarInfo(name="nested/file.txt")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    destination = extract_tar_member(archive_path, "nested/file.txt", tmp_path / "out" / "file.txt")
    assert destination.read_text() == "important content"


def test_api_key_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYST_MCP_API_KEY", "secret")
    app = create_app()
    client = TestClient(app)
    assert client.get("/health").status_code == 200
    assert client.post("/mcp", json={}).status_code == 401
