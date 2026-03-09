from __future__ import annotations

from contextlib import asynccontextmanager
import json
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from .config import MCPConnectionConfig


class MCPGateway:
    def __init__(self, config: MCPConnectionConfig) -> None:
        self.config = config

    async def list_tools(self) -> list[dict[str, Any]]:
        async with self._session() as session:
            tools = await session.list_tools()
            items = getattr(tools, "tools", tools)
            normalized: list[dict[str, Any]] = []
            for tool in items:
                normalized.append(
                    {
                        "name": getattr(tool, "name", None) or tool["name"],
                        "description": getattr(tool, "description", "") or tool.get("description", ""),
                        "inputSchema": getattr(tool, "inputSchema", None) or tool.get("inputSchema") or {"type": "object", "properties": {}},
                    }
                )
            return normalized

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        async with self._session() as session:
            result = await session.call_tool(name, arguments=arguments)
            return self._normalize_result(result)

    def _normalize_result(self, result: Any) -> dict[str, Any]:
        structured = getattr(result, "structuredContent", None)
        if structured is None and isinstance(result, dict):
            structured = result.get("structuredContent")
        content = getattr(result, "content", None)
        if content is None and isinstance(result, dict):
            content = result.get("content")
        text_parts: list[str] = []
        for item in content or []:
            if isinstance(item, dict) and item.get("type") == "text":
                text_parts.append(item.get("text", ""))
            elif hasattr(item, "text"):
                text_parts.append(item.text)
            else:
                text_parts.append(str(item))
        payload = structured or {}
        if not payload and text_parts:
            try:
                payload = json.loads("\n".join(text_parts))
            except json.JSONDecodeError:
                payload = {"text": "\n".join(text_parts)}
        return payload if isinstance(payload, dict) else {"data": payload}

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self.config.api_key,
            "accept": "application/json, text/event-stream",
        }

    def _mcp_url(self) -> str:
        return f"{self.config.base_url.rstrip('/')}{self.config.mcp_path}"

    @asynccontextmanager
    async def _session(self):
        async with streamablehttp_client(
            self._mcp_url(),
            headers=self._headers(),
            timeout=self.config.timeout_seconds,
        ) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                yield session
