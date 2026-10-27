"""Runtime configuration."""

from __future__ import annotations

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    anthropic_api_key: str = ""

    #: Claude Opus 5 on the text channels.
    model: str = "claude-opus-5"

    #: Our own model, on the RTX 3090 at his place: Ollama speaks the Messages
    #: API, so the same client talks to it at another address. Empty = Claude
    #: only. On 27 Oct qwen3.8:27b passed the DentPlus scenarios Claude does
    #: (bookings, cancels, nothing invented) at ~3s a reply. When it does not
    #: answer, the turn goes to Claude.
    local_llm_url: str = ""
    #: Checked by the gateway in front of Ollama (sent as x-api-key).
    local_llm_key: str = ""
    local_llm_model: str = "qwen3.8:27b"
    #: Ollama's default for qwen3.8 is 1. Replaying his 27 Oct call at 1, it
    #: asked "Cât timp mai aveți nevoie până vine colegul?" and read a tool
    #: call aloud.
    local_llm_temperature: float = 0.3
    #: The phone too, his call on 27 Oct with no Claude credit left: the local
    #: model's first word came at 1.7s against Haiku's 0.8s, which the caller
    #: hears. Set to "whatsapp,web" to give the phone back to Claude.
    local_llm_channels: str = "whatsapp,web,voice"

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
    #: Sonnet 5.5 since 2026-10-10: measured on DentPlus's own prompt and
    #: tools, its first word came at 0.64–0.78s against Sonnet 5's 0.76–0.86
    #: (Opus 5.5 ~1.0s), and it is the newer model.
    #: Haiku 5.5 since 2026-10-11, his choice: with no filler before the
    #: hours and the prices, the caller waits for the model's first sentence,
    #: and Haiku's came at ~0.9–1.1s against Sonnet 5.5's ~1.7–2.3s on the
    #: same prompt. It said "nouă seara" for 19:00 and asked "Mai aveți alte
    #: întrebări?" from turn two until the prompt was made plainer.
    voice_model: str = "claude-haiku-5-5"
    #: ElevenLabs voice, from the voice library, given by Alexandru on
    #: 2026-10-10. Before it, k1tFw6wFoibtJrwu6GTz (2026-09-20), which he
    #: came to dislike on every model tried; before that Rachel, an English
    #: voice reading Romanian. Synthesised on Vapi's own ElevenLabs key.
    voice_id: str = "gbLy9ep70G3JW53cTzFC"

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

    @field_validator("local_llm_url", "local_llm_key", mode="after")
    @classmethod
    def _strip(cls, value: str) -> str:
        # Pasted into a dashboard, a key picks up a space or a newline, and
        # the gateway compares it to the byte.
        return value.strip()

    def local_for(self, channel: str) -> bool:
        """Whether this channel's turns go to our own model first."""
        channels = {c.strip() for c in self.local_llm_channels.split(",")}
        return bool(self.local_llm_url) and channel in channels

    def model_for(self, channel: str) -> str:
        return self.voice_model if channel == "voice" else self.model

    def effort_for(self, channel: str) -> str:
        """Voice trades depth for latency; text channels can afford more."""
        return "low" if channel == "voice" else "medium"


settings = Settings()
