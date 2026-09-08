"""Runtime configuration."""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    anthropic_api_key: str = ""

    #: Claude Opus 5 across all channels. If voice latency at low effort proves
    #: too slow in production, that route -- and only that route -- drops to
    #: claude-sonnet-5. Measure before changing.
    model: str = "claude-opus-5"

    supabase_url: str = ""
    supabase_service_role_key: str = ""
    database_url: str = ""

    whatsapp_verify_token: str = ""
    whatsapp_app_secret: str = ""

    log_level: str = "INFO"

    def effort_for(self, channel: str) -> str:
        """Voice trades depth for latency; text channels can afford more."""
        return "low" if channel == "voice" else "medium"


settings = Settings()
