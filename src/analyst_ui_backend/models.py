from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from .config import UIBackendConfig


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    messages: list[ChatMessage]


class ToolTrace(BaseModel):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] = Field(default_factory=dict)


class PaperAttachment(BaseModel):
    canonical_id: str
    title: str
    provider: str | None = None
    source_id: str | None = None


class ChatResponse(BaseModel):
    assistant: ChatMessage
    tool_traces: list[ToolTrace] = Field(default_factory=list)
    attachments: list[PaperAttachment] = Field(default_factory=list)


class ConnectionTestResult(BaseModel):
    ok: bool
    detail: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class ConfigResponse(BaseModel):
    config: UIBackendConfig


class CollectionSummary(BaseModel):
    name: str
    description: str | None = None
    default_sources: list[str] = Field(default_factory=list)
    paper_count: int = 0
    chunk_count: int = 0
    artifact_count: int = 0
    has_local_artifacts: bool = False


class CollectionListResponse(BaseModel):
    collections: list[CollectionSummary] = Field(default_factory=list)
