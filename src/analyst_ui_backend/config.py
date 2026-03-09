from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class MCPConnectionConfig(BaseModel):
    base_url: str = "http://localhost:8000"
    mcp_path: str = "/mcp"
    api_key: str = "change-me"
    timeout_seconds: float = 60.0


class LLMConnectionConfig(BaseModel):
    base_url: str = "http://localhost:4000"
    model: str = "gpt-4o-mini"
    api_key: str | None = None
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)


class UIRuntimeConfig(BaseModel):
    max_tool_steps: int = Field(default=6, ge=1, le=20)
    default_sources: list[str] = Field(default_factory=lambda: ["arxiv", "openalex"])
    default_lookback_days: int = Field(default=1, ge=1, le=30)


class UIBackendConfig(BaseModel):
    mcp: MCPConnectionConfig = Field(default_factory=MCPConnectionConfig)
    llm: LLMConnectionConfig = Field(default_factory=LLMConnectionConfig)
    ui: UIRuntimeConfig = Field(default_factory=UIRuntimeConfig)


class UIBackendSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ANALYST_UI_", extra="ignore")

    host: str = "0.0.0.0"
    port: int = 8080
    config_path: Path = Path("config/ui-backend.yaml")
    mcp_base_url: str | None = None
    mcp_path: str | None = None
    mcp_api_key: str | None = None
    mcp_timeout_seconds: float | None = None
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_api_key: str | None = None
    llm_temperature: float | None = None
    ui_max_tool_steps: int | None = None
    ui_default_sources: list[str] | None = None
    ui_default_lookback_days: int | None = None


class ConfigStore:
    def __init__(self, settings: UIBackendSettings) -> None:
        self.settings = settings
        self.settings.config_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.settings.config_path.exists():
            self.save(UIBackendConfig())

    def load(self) -> UIBackendConfig:
        payload = yaml.safe_load(self.settings.config_path.read_text()) or {}
        config = UIBackendConfig.model_validate(payload)
        return self._apply_overrides(config)

    def save(self, config: UIBackendConfig) -> UIBackendConfig:
        self.settings.config_path.write_text(
            yaml.safe_dump(config.model_dump(mode="json"), sort_keys=False),
        )
        return self._apply_overrides(config)

    def _apply_overrides(self, config: UIBackendConfig) -> UIBackendConfig:
        effective = config.model_copy(deep=True)
        if self.settings.mcp_base_url:
            effective.mcp.base_url = self.settings.mcp_base_url
        if self.settings.mcp_path:
            effective.mcp.mcp_path = self.settings.mcp_path
        if self.settings.mcp_api_key:
            effective.mcp.api_key = self.settings.mcp_api_key
        if self.settings.mcp_timeout_seconds is not None:
            effective.mcp.timeout_seconds = self.settings.mcp_timeout_seconds
        if self.settings.llm_base_url:
            effective.llm.base_url = self.settings.llm_base_url
        if self.settings.llm_model:
            effective.llm.model = self.settings.llm_model
        if self.settings.llm_api_key:
            effective.llm.api_key = self.settings.llm_api_key
        if self.settings.llm_temperature is not None:
            effective.llm.temperature = self.settings.llm_temperature
        if self.settings.ui_max_tool_steps is not None:
            effective.ui.max_tool_steps = self.settings.ui_max_tool_steps
        if self.settings.ui_default_sources is not None:
            effective.ui.default_sources = list(self.settings.ui_default_sources)
        if self.settings.ui_default_lookback_days is not None:
            effective.ui.default_lookback_days = self.settings.ui_default_lookback_days
        return effective
