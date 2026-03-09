from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from analyst_ui_backend.api import create_app
from analyst_ui_backend.config import UIBackendConfig, UIBackendSettings
from analyst_ui_backend.models import ChatMessage
from analyst_ui_backend.service import UIBackendService


def configure_ui_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    config_path = tmp_path / "ui-backend.yaml"
    monkeypatch.setenv("ANALYST_UI_CONFIG_PATH", str(config_path))
    return config_path


class FakeGateway:
    tools = [
        {
            "name": "search_literature",
            "description": "Search academic and research sources.",
            "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
        }
    ]
    next_result: dict[str, object] = {
        "papers": [
            {
                "canonical_id": "paper:embodied-ai-2026",
                "title": "Embodied AI for Contested Logistics Planning",
                "provider": "openalex",
                "source_id": "W428571",
            }
        ]
    }
    should_fail = False

    def __init__(self, config) -> None:
        self.config = config

    async def list_tools(self) -> list[dict[str, object]]:
        return list(self.tools)

    async def call_tool(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
        if self.should_fail:
            raise RuntimeError(f"{name} upstream unavailable")
        return dict(self.next_result)


def completion_message(content: str = "", tool_calls: list[dict[str, object]] | None = None) -> dict[str, object]:
    return {"choices": [{"message": {"content": content, "tool_calls": tool_calls or []}}]}


@pytest.mark.asyncio
async def test_ui_backend_config_round_trip_persists_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = configure_ui_env(monkeypatch, tmp_path)
    service = UIBackendService(UIBackendSettings())

    original = service.get_config()
    updated = original.model_copy(deep=True)
    updated.mcp.base_url = "http://localhost:9000"
    updated.llm.model = "anthropic/claude-3.7-sonnet"
    updated.ui.max_tool_steps = 4

    saved = service.save_config(updated)
    reloaded = service.get_config()

    assert saved.mcp.base_url == "http://localhost:9000"
    assert reloaded.llm.model == "anthropic/claude-3.7-sonnet"
    assert "localhost:9000" in config_path.read_text()


def test_ui_backend_env_overrides_take_precedence_over_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = configure_ui_env(monkeypatch, tmp_path)
    config_path.write_text(
        """
mcp:
  base_url: http://localhost:8000
  mcp_path: /mcp
  api_key: change-me
llm:
  base_url: http://localhost:4000
  model: gpt-4o-mini
  api_key: null
ui:
  max_tool_steps: 6
  default_sources: [arxiv, openalex]
  default_lookback_days: 1
""".strip()
    )
    monkeypatch.setenv("ANALYST_UI_MCP_BASE_URL", "http://api:8000")
    monkeypatch.setenv("ANALYST_UI_MCP_API_KEY", "Password1!")
    monkeypatch.setenv("ANALYST_UI_LLM_BASE_URL", "https://gateway.ai-ops.umd-arlis.org")
    monkeypatch.setenv("ANALYST_UI_LLM_MODEL", "openai/bedrock-claude-sonnet-4")
    monkeypatch.setenv("ANALYST_UI_LLM_API_KEY", "secret-key")

    config = UIBackendService(UIBackendSettings()).get_config()

    assert config.mcp.base_url == "http://api:8000"
    assert config.mcp.api_key == "Password1!"
    assert config.llm.base_url == "https://gateway.ai-ops.umd-arlis.org"
    assert config.llm.model == "openai/bedrock-claude-sonnet-4"


def test_ui_backend_invalid_yaml_raises_validation_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = configure_ui_env(monkeypatch, tmp_path)
    config_path.write_text("mcp: [broken")

    with pytest.raises(Exception):
        UIBackendService(UIBackendSettings()).get_config()


@pytest.mark.asyncio
async def test_ui_backend_connection_tests_report_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configure_ui_env(monkeypatch, tmp_path)
    monkeypatch.setattr("analyst_ui_backend.service.MCPGateway", FakeGateway)

    async def fake_completion(**kwargs):
        return {"choices": [{"message": {"content": "OK"}}]}

    monkeypatch.setattr("analyst_ui_backend.service.acompletion", fake_completion)
    service = UIBackendService(UIBackendSettings())

    mcp = await service.test_mcp()
    llm = await service.test_llm()

    assert mcp.ok is True
    assert mcp.metadata["tool_count"] == 1
    assert llm.detail == "Connected to LiteLLM backend."
    assert llm.metadata["sample"] == "OK"


@pytest.mark.asyncio
async def test_ui_backend_chat_handles_tool_loop_and_collects_attachments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configure_ui_env(monkeypatch, tmp_path)
    monkeypatch.setattr("analyst_ui_backend.service.MCPGateway", FakeGateway)
    calls = iter(
        [
            completion_message(
                content="I will check the literature.",
                tool_calls=[
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "search_literature", "arguments": '{"query":"embodied ai logistics"}'},
                    }
                ],
            ),
            completion_message(content="I found one relevant paper and attached it below."),
        ]
    )

    async def fake_completion(**kwargs):
        return next(calls)

    monkeypatch.setattr("analyst_ui_backend.service.acompletion", fake_completion)
    service = UIBackendService(UIBackendSettings())

    response = await service.chat([ChatMessage(role="user", content="Find recent embodied AI logistics work in openalex.")])

    assert response.assistant.content.startswith("I found one relevant paper")
    assert response.tool_traces[0].name == "search_literature"
    assert response.attachments[0].canonical_id == "paper:embodied-ai-2026"


@pytest.mark.asyncio
async def test_ui_backend_chat_reports_invalid_tool_arguments_without_crashing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configure_ui_env(monkeypatch, tmp_path)
    monkeypatch.setattr("analyst_ui_backend.service.MCPGateway", FakeGateway)
    calls = iter(
        [
            completion_message(
                content="Attempting tool call.",
                tool_calls=[
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "search_literature", "arguments": '{"query": "embodied ai",}'},
                    }
                ],
            ),
            completion_message(content="The tool arguments were invalid, so I could not complete the search."),
        ]
    )

    async def fake_completion(**kwargs):
        return next(calls)

    monkeypatch.setattr("analyst_ui_backend.service.acompletion", fake_completion)
    service = UIBackendService(UIBackendSettings())

    response = await service.chat([ChatMessage(role="user", content="Search openalex for embodied AI.")])

    assert response.tool_traces[0].result["error"] == "invalid_tool_arguments"
    assert response.assistant.content.startswith("The tool arguments were invalid")


@pytest.mark.asyncio
async def test_ui_backend_chat_reports_tool_failures_and_budget_exhaustion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configure_ui_env(monkeypatch, tmp_path)
    FakeGateway.should_fail = True
    monkeypatch.setattr("analyst_ui_backend.service.MCPGateway", FakeGateway)
    calls = iter(
        [
            completion_message(
                content="Calling MCP.",
                tool_calls=[
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "search_literature", "arguments": '{"query":"logistics resilience"}'},
                    }
                ],
            ),
            completion_message(
                content="Retrying MCP.",
                tool_calls=[
                    {
                        "id": "call-2",
                        "type": "function",
                        "function": {"name": "search_literature", "arguments": '{"query":"logistics resilience"}'},
                    }
                ],
            ),
        ]
    )

    async def fake_completion(**kwargs):
        return next(calls)

    monkeypatch.setattr("analyst_ui_backend.service.acompletion", fake_completion)
    service = UIBackendService(UIBackendSettings())
    config = service.get_config()
    config.ui.max_tool_steps = 2
    service.save_config(config)

    response = await service.chat([ChatMessage(role="user", content="Search openalex for logistics resilience.")])

    assert response.tool_traces[0].result["error"] == "tool_call_failed"
    assert response.assistant.content == "Tool budget exhausted before the model returned a final answer."
    FakeGateway.should_fail = False


@pytest.mark.asyncio
@respx.mock
async def test_ui_backend_get_paper_detail_and_proxy_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configure_ui_env(monkeypatch, tmp_path)
    service = UIBackendService(UIBackendSettings())
    config = service.get_config()
    config.mcp.base_url = "http://mcp.local"
    config.mcp.api_key = "secret"
    service.save_config(config)

    respx.get("http://mcp.local/api/papers/paper:embodied-ai-2026").mock(
        return_value=httpx.Response(200, json={"paper": {"canonical_id": "paper:embodied-ai-2026", "title": "Embodied AI for Contested Logistics Planning"}})
    )
    respx.get("http://mcp.local/api/papers/paper:embodied-ai-2026/artifact").mock(
        return_value=httpx.Response(200, content=b"%PDF-1.4 fixture", headers={"content-type": "application/pdf"})
    )

    detail = await service.get_paper_detail("paper:embodied-ai-2026")
    artifact = await service.proxy_artifact("paper:embodied-ai-2026", suffix=".pdf", kind="pdf")

    assert detail["paper"]["title"] == "Embodied AI for Contested Logistics Planning"
    assert artifact.headers["content-type"] == "application/pdf"
    assert artifact.content.startswith(b"%PDF")


@pytest.mark.asyncio
@respx.mock
async def test_ui_backend_capabilities_collections_and_download_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configure_ui_env(monkeypatch, tmp_path)
    service = UIBackendService(UIBackendSettings())
    config = service.get_config()
    config.mcp.base_url = "http://mcp.local"
    config.mcp.api_key = "secret"
    service.save_config(config)

    respx.get("http://mcp.local/api/capabilities").mock(
        return_value=httpx.Response(200, json={"service_name": "analyst-mcp", "providers": ["arxiv", "openalex"], "mcp_tools": ["search_literature"], "workflows": ["Search providers"], "artifact_storage_backend": "local", "artifact_storage_detail": "Local storage root is /tmp/articles.", "current_date": "2026-03-09"})
    )
    respx.get("http://mcp.local/api/collections").mock(
        return_value=httpx.Response(200, json={"collections": [{"name": "mission-logistics", "paper_count": 2, "chunk_count": 4, "artifact_count": 1, "has_local_artifacts": True, "default_sources": ["openalex"]}]})
    )
    respx.post("http://mcp.local/api/papers/paper:embodied-ai-2026/download").mock(
        return_value=httpx.Response(200, json={"downloads": [{"canonical_id": "paper:embodied-ai-2026"}]})
    )

    capabilities = await service.get_capabilities()
    collections = await service.get_collections()
    download = await service.download_paper("paper:embodied-ai-2026")

    assert capabilities["service_name"] == "analyst-mcp"
    assert collections.collections[0].name == "mission-logistics"
    assert download["downloads"][0]["canonical_id"] == "paper:embodied-ai-2026"


def test_ui_backend_api_routes_return_structured_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configure_ui_env(monkeypatch, tmp_path)
    app = create_app()

    async def exploding_chat(messages):
        raise RuntimeError("tool routing failed")

    async def exploding_paper(canonical_id: str):
        raise httpx.HTTPStatusError("upstream missing", request=httpx.Request("GET", "http://mcp.local"), response=httpx.Response(404))

    app.state.service.chat = exploding_chat  # type: ignore[method-assign]
    app.state.service.get_paper_detail = exploding_paper  # type: ignore[method-assign]

    with TestClient(app) as client:
        chat = client.post("/api/chat", json={"messages": [{"role": "user", "content": "Search for embodied AI."}]})
        paper = client.get("/api/papers/paper:missing")

    assert chat.status_code == 502
    assert chat.json()["detail"] == "tool routing failed"
    assert paper.status_code == 502
    assert "upstream missing" in paper.json()["detail"]
