from __future__ import annotations

import json
from json import JSONDecodeError
from typing import Any

import httpx
from litellm import acompletion

from .config import ConfigStore, UIBackendConfig, UIBackendSettings
from .mcp_client import MCPGateway
from .models import ChatMessage, ChatResponse, ConnectionTestResult, PaperAttachment, ToolTrace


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

    async def chat(self, messages: list[ChatMessage]) -> ChatResponse:
        config = self.get_config()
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
                    "Prefer tool use for factual claims. When citing papers, mention titles directly."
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
        for key in ("papers", "results", "source_papers"):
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
