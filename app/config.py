"""Runtime configuration."""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    anthropic_api_key: str = ""

    #: Claude Opus 5 on the text channels.
    model: str = "claude-opus-5"

    supabase_url: str = ""
    supabase_service_role_key: str = ""
    database_url: str = ""

    whatsapp_verify_token: str = ""
    whatsapp_app_secret: str = ""

    # --- voice (Vapi) ---
    vapi_api_key: str = ""
    vapi_secret: str = ""
    #: Measured 2026-09-12 on a short spoken answer: Opus 3.1s, Sonnet 2.3s,
    #: with the pause detector and the database on top. A caller notices every
    #: one of those seconds; the difference in answer quality on "cât costă o
    #: consultație" they do not.
    voice_model: str = "claude-sonnet-5"
    #: ElevenLabs voice. Chosen by Alexandru on 2026-09-20 from the voice
    #: library: a warm female voice recorded in Romanian. Before it, the
    #: default was Rachel (21m00Tcm4TlvDq8ikWAM), an English voice reading
    #: Romanian text. Synthesised on Vapi's own ElevenLabs key.
    voice_id: str = "k1tFw6wFoibtJrwu6GTz"

    # --- messaging fallbacks ---
    twilio_sid: str = ""
    twilio_token: str = ""
    twilio_from: str = ""
    resend_api_key: str = ""
    email_from: str = "Receptio <noreply@receptio.ro>"

    # --- google calendar ---
    google_client_id: str = ""
    google_client_secret: str = ""

    #: Public base URL, needed so Vapi can call us back.
    public_url: str = "http://localhost:8000"

    log_level: str = "INFO"

    def model_for(self, channel: str) -> str:
        return self.voice_model if channel == "voice" else self.model

    def effort_for(self, channel: str) -> str:
        """Voice trades depth for latency; text channels can afford more."""
        return "low" if channel == "voice" else "medium"


settings = Settings()
