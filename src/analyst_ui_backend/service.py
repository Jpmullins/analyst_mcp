from __future__ import annotations

import json
from json import JSONDecodeError
from typing import Any

import httpx
from litellm import acompletion

from .config import ConfigStore, UIBackendConfig, UIBackendSettings
from .mcp_client import MCPGateway
from .models import ChatMessage, ChatResponse, CollectionListResponse, ConnectionTestResult, PaperAttachment, ToolTrace


class UIBackendService:
    def __init__(self, settings: UIBackendSettings) -> None:
        self.settings = settings
        self.config_store = ConfigStore(settings)

    def get_config(self) -> UIBackendConfig:
        return self.config_store.load()

    def save_config(self, config: UIBackendConfig) -> UIBackendConfig:
        return self.config_store.save(config)

    async def test_mcp(self) -> ConnectionTestResult:
        config = self.get_config()
        gateway = MCPGateway(config.mcp)
        tools = await gateway.list_tools()
        return ConnectionTestResult(
            ok=True,
            detail="Connected to MCP server.",
            metadata={"tool_count": len(tools), "tool_names": [tool["name"] for tool in tools]},
        )

    async def test_llm(self) -> ConnectionTestResult:
        config = self.get_config()
        response = await acompletion(
            model=config.llm.model,
            base_url=config.llm.base_url,
            api_key=config.llm.api_key,
            temperature=0,
            messages=[{"role": "user", "content": "Reply with OK."}],
        )
        message = response["choices"][0]["message"]["content"]
        return ConnectionTestResult(ok=True, detail="Connected to LiteLLM backend.", metadata={"sample": message})

    async def get_capabilities(self) -> dict[str, Any]:
        config = self.get_config()
        async with httpx.AsyncClient(timeout=httpx.Timeout(config.mcp.timeout_seconds)) as client:
            response = await client.get(
                f"{config.mcp.base_url.rstrip('/')}/api/capabilities",
                headers={"x-api-key": config.mcp.api_key},
            )
            response.raise_for_status()
            return response.json()

    async def get_collections(self) -> CollectionListResponse:
        config = self.get_config()
        async with httpx.AsyncClient(timeout=httpx.Timeout(config.mcp.timeout_seconds)) as client:
            response = await client.get(
                f"{config.mcp.base_url.rstrip('/')}/api/collections",
                headers={"x-api-key": config.mcp.api_key},
            )
            response.raise_for_status()
            return CollectionListResponse.model_validate(response.json())

    async def create_collection(self, name: str, description: str | None = None) -> dict[str, Any]:
        config = self.get_config()
        async with httpx.AsyncClient(timeout=httpx.Timeout(config.mcp.timeout_seconds)) as client:
            response = await client.post(
                f"{config.mcp.base_url.rstrip('/')}/api/collections/{name}",
                headers={"x-api-key": config.mcp.api_key},
                json={"description": description, "default_sources": config.ui.default_sources},
            )
            response.raise_for_status()
            return response.json()

    async def chat(self, messages: list[ChatMessage]) -> ChatResponse:
        config = self.get_config()
        latest_user = next((message.content for message in reversed(messages) if message.role == "user"), "")
        if self._needs_scope_clarification(latest_user):
            collections = await self.get_collections()
            available = ", ".join(collection.name for collection in collections.collections[:6]) or "none yet"
            prompt = (
                "Which sources should I use for this search? Choose one or more of: "
                "arxiv, openalex, semantic_scholar, or one of your collections. "
                f"Available collections: {available}."
            )
            return ChatResponse(assistant=ChatMessage(role="assistant", content=prompt))
        if self._is_capability_question(latest_user) or self._is_collection_explanation_question(latest_user):
            capabilities = await self.get_capabilities()
            collections = await self.get_collections()
            collection_names = ", ".join(collection.name for collection in collections.collections[:8]) or "none yet"
            content = (
                f"This MCP server can search {', '.join(capabilities.get('providers', []))}, create and inspect named collections, "
                "download and index paper artifacts for grounded RAG, run recommendations, daily scans, and literature reviews. "
                f"Collections are persistent named sets of papers you can reuse for RAG. Current collections: {collection_names}."
            )
            return ChatResponse(assistant=ChatMessage(role="assistant", content=content))
        gateway = MCPGateway(config.mcp)
        tools = await gateway.list_tools()
        tool_defs = [
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["inputSchema"] or {"type": "object", "properties": {}},
                },
            }
            for tool in tools
        ]
        llm_messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    "You are a research analyst assistant operating through MCP tools. "
                    "Prefer tool use for factual claims. When citing papers, mention titles directly. "
                    "Collections are persistent named paper sets that can be reused for RAG. "
                    "If the user asks for top papers, reviews, recommendations, or broad searches without specifying sources or a collection, "
                    "ask a short follow-up naming these options: arxiv, openalex, semantic_scholar, or a collection. "
                    "If the user asks what the server can do or what a collection is, use the capabilities and collection tools. "
                    "If a paper has no local artifacts, explain that it has not been collected yet and mention the external links or collect workflow."
                ),
            }
        ]
        llm_messages.extend(message.model_dump(mode="json") for message in messages)
        tool_traces: list[ToolTrace] = []
        attachments: list[PaperAttachment] = []

        for _ in range(config.ui.max_tool_steps):
            response = await acompletion(
                model=config.llm.model,
                base_url=config.llm.base_url,
                api_key=config.llm.api_key,
                temperature=config.llm.temperature,
                messages=llm_messages,
                tools=tool_defs,
                tool_choice="auto",
            )
            message = response["choices"][0]["message"]
            tool_calls = message.get("tool_calls") or []
            assistant_content = message.get("content") or ""
            if not tool_calls:
                return ChatResponse(
                    assistant=ChatMessage(role="assistant", content=assistant_content),
                    tool_traces=tool_traces,
                    attachments=self._dedupe_attachments(attachments),
                )

            llm_messages.append(
                {
                    "role": "assistant",
                    "content": assistant_content,
                    "tool_calls": tool_calls,
                }
            )
            for call in tool_calls:
                function = call.get("function") or {}
                name = function.get("name", "")
                raw_arguments = function.get("arguments", "{}")
                try:
                    arguments = json.loads(raw_arguments) if isinstance(raw_arguments, str) and raw_arguments else {}
                except JSONDecodeError as exc:
                    arguments = {}
                    result = {"error": "invalid_tool_arguments", "detail": str(exc), "tool": name}
                else:
                    try:
                        result = await gateway.call_tool(name, arguments)
                    except Exception as exc:
                        result = {"error": "tool_call_failed", "detail": str(exc), "tool": name}
                tool_traces.append(ToolTrace(name=name, arguments=arguments, result=result))
                attachments.extend(self._extract_attachments(result))
                llm_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        "name": name,
                        "content": json.dumps(result),
                    }
                )

        return ChatResponse(
            assistant=ChatMessage(role="assistant", content="Tool budget exhausted before the model returned a final answer."),
            tool_traces=tool_traces,
            attachments=self._dedupe_attachments(attachments),
        )

    async def get_paper_detail(self, canonical_id: str) -> dict[str, Any]:
        config = self.get_config()
        async with httpx.AsyncClient(timeout=httpx.Timeout(config.mcp.timeout_seconds)) as client:
            response = await client.get(
                f"{config.mcp.base_url.rstrip('/')}/api/papers/{canonical_id}",
                headers={"x-api-key": config.mcp.api_key},
            )
            response.raise_for_status()
            return response.json()

    async def proxy_artifact(self, canonical_id: str, suffix: str | None, kind: str) -> httpx.Response:
        config = self.get_config()
        async with httpx.AsyncClient(timeout=httpx.Timeout(config.mcp.timeout_seconds)) as client:
            response = await client.get(
                f"{config.mcp.base_url.rstrip('/')}/api/papers/{canonical_id}/artifact",
                params={"suffix": suffix, "kind": kind},
                headers={"x-api-key": config.mcp.api_key},
            )
            response.raise_for_status()
            return response

    async def download_paper(self, canonical_id: str, preferred_formats: list[str] | None = None) -> dict[str, Any]:
        config = self.get_config()
        async with httpx.AsyncClient(timeout=httpx.Timeout(config.mcp.timeout_seconds)) as client:
            response = await client.post(
                f"{config.mcp.base_url.rstrip('/')}/api/papers/{canonical_id}/download",
                headers={"x-api-key": config.mcp.api_key},
                json={"preferred_formats": preferred_formats or ["pdf"]},
            )
            response.raise_for_status()
            return response.json()

    def _extract_attachments(self, payload: dict[str, Any]) -> list[PaperAttachment]:
        attachments: list[PaperAttachment] = []

        def add_paper(candidate: dict[str, Any]) -> None:
            canonical_id = candidate.get("canonical_id")
            title = candidate.get("title")
            if canonical_id and title:
                attachments.append(
                    PaperAttachment(
                        canonical_id=canonical_id,
                        title=title,
                        provider=candidate.get("provider"),
                        source_id=candidate.get("source_id"),
                    )
                )

        for key in ("paper",):
            value = payload.get(key)
            if isinstance(value, dict):
                add_paper(value)
        for key in ("papers", "results", "source_papers", "sample_papers"):
            value = payload.get(key)
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        add_paper(item)
        recs = payload.get("recommendations")
        if isinstance(recs, list):
            for item in recs:
                if isinstance(item, dict):
                    add_paper(item)
        downloads = payload.get("downloaded")
        if isinstance(downloads, list):
            for item in downloads:
                if isinstance(item, dict) and item.get("canonical_id"):
                    attachments.append(
                        PaperAttachment(
                            canonical_id=item["canonical_id"],
                            title=item["canonical_id"],
                            provider=item.get("provider"),
                        )
                    )
        return attachments

    def _dedupe_attachments(self, attachments: list[PaperAttachment]) -> list[PaperAttachment]:
        deduped: dict[str, PaperAttachment] = {}
        for attachment in attachments:
            deduped[attachment.canonical_id] = attachment
        return list(deduped.values())

    def _needs_scope_clarification(self, content: str) -> bool:
        lowered = content.lower()
        if not lowered.strip():
            return False
        if self._contains_source_or_collection_scope(lowered):
            return False
        search_terms = ("top ", "find", "search", "papers on", "literature review", "recommend", "daily scan", "review ")
        return any(term in lowered for term in search_terms)

    def _contains_source_or_collection_scope(self, content: str) -> bool:
        return any(token in content for token in ("arxiv", "openalex", "semantic scholar", "semantic_scholar", "collection"))

    def _is_capability_question(self, content: str) -> bool:
        lowered = content.lower()
        return "what can" in lowered or "capabilities" in lowered or "what does the mcp server" in lowered

    def _is_collection_explanation_question(self, content: str) -> bool:
        lowered = content.lower()
        return "what is a collection" in lowered or "what's a collection" in lowered
