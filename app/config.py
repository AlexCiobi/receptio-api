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

    # --- voice (Vapi) ---
    vapi_api_key: str = ""
    vapi_secret: str = ""
    voice_model: str = "claude-sonnet-5"
    voice_id: str = "21m00Tcm4TlvDq8ikWAM"

    # --- messaging fallbacks ---
    twilio_sid: str = ""
    twilio_token: str = ""
    twilio_from: str = ""
    resend_api_key: str = ""
    email_from: str = "Recepta <noreply@recepta.ro>"

    # --- google calendar ---
    google_client_id: str = ""
    google_client_secret: str = ""

    #: Public base URL, needed so Vapi can call us back.
    public_url: str = "http://localhost:8000"

    log_level: str = "INFO"

    def effort_for(self, channel: str) -> str:
        """Voice trades depth for latency; text channels can afford more."""
        return "low" if channel == "voice" else "medium"


settings = Settings()
