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

    # --- voice, our own agent (app/channels/phone, LiveKit) ---
    livekit_url: str = ""
    livekit_api_key: str = ""
    livekit_api_secret: str = ""
    soniox_api_key: str = ""
    #: Deepgram on our own account (13 Oct: LiveKit's inference credit, which
    #: paid for Deepgram until then, was spent). Empty: through LiveKit.
    deepgram_api_key: str = ""
    #: The transcriber: "soniox" (our own key, EU endpoint, the one that
    #: hears Romanian right on the Vapi line) or "deepgram" (Nova-3 through
    #: LiveKit's own credit, for when there is no Soniox key).
    phone_stt: str = "deepgram"
    #: The voice: "cartesia" (Sonic 3 in Romanian through LiveKit's credit)
    #: until ElevenLabs is available, then "elevenlabs" with `voice_id`.
    phone_tts: str = "cartesia"
    #: Whether our own line opens with ANNOUNCEMENT (AI + recording notice).
    #: Off on the demo line since 14 Oct, his call: the sentence costs time
    #: and voice credit on every call. A real client's line needs it back
    #: (AI Act transparency, recording consent).
    phone_announcement: bool = True
    #: Noise filter on the caller's audio: "nc" takes out noise and keeps every
    #: voice; "bvc" (Krisp background-voice cancellation) keeps only the voice
    #: near the microphone. 23 Oct: his demo call on speakerphone, people
    #: around: BVC took his own voice out as background and she heard nothing
    #: for 18 s. Quieter voices around the caller are taken out by level in
    #: agent.py instead.
    phone_noise: str = "nc"
    #: The model for lean turns on our own voice line (LiveKit Inference id);
    #: empty = Claude for everything. gpt-4.1 since 13 Oct: gpt-5.4-mini, a
    #: little faster, read its own four offers as all that was free ("mai
    #: târziu nu aveți?" -> "nu", with the day free until 18:30), 3 times in
    #: 3; gpt-4.1 9 in 9 on the same follow-ups, first clause 0.70s. Then
    #: LiveKit's inference credit ran out mid-call ("LLM token credit quota
    #: exceeded"): Claude on our own key, "anthropic/<model>". Haiku 5.5
    #: asked a known caller for his name and sent "Miercuri aveți liber?" to
    #: the slow path (6.6s); Sonnet 5.5 got all six turns of the same dialog
    #: right and booked, first sound 1.6-2.3s.
    phone_lean_model: str = "anthropic/claude-sonnet-5-5"
    #: The Cartesia voice when `phone_tts` is "cartesia": "Andrada", the one
    #: female ro-RO voice in Cartesia's library on 12 Oct ("clear and
    #: monotone"). Any other voice can be localized to Romanian in Cartesia.
    phone_voice: str = "34acfaee-c556-41ee-a5f6-c687fb20357c"
    cartesia_api_key: str = ""
    elevenlabs_api_key: str = ""
    #: The name LiveKit dispatches phone calls to.
    phone_agent_name: str = "receptio"
    #: "pipeline": transcriber -> Claude -> Cartesia (brain.py); "realtime":
    #: one model hears and speaks. Back on "pipeline" after his realtime call
    #: (12 Oct): the greeting was cut by line noise, the OpenAI voice read
    #: Romanian with an English accent and wrote it badly ("zici că e
    #: analfabet"); Claude and the Andrada voice he had found good.
    phone_engine: str = "pipeline"
    #: The speech-to-speech model for `phone_engine` "realtime": a LiveKit
    #: Inference model ("openai/gpt-realtime-2.1", "xai/grok-voice"), paid from
    #: the LiveKit credit with no account of its own, or "google" for Gemini
    #: Live with `google_api_key` (AI Studio refused his Google account,
    #: "Account not supported", 12 Oct).
    phone_realtime: str = "openai/gpt-realtime-2.1"
    phone_realtime_voice: str = "marin"
    google_api_key: str = ""
    phone_gemini_model: str = "gemini-3.8-live"
    phone_gemini_voice: str = "Kore"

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

    # --- the Analyst (app/analyst), the dashboard's paid tab ---
    #: The strongest model: an answer the owner acts on is worth its cost
    #: (measured per question in analyst_messages.usage).
    analyst_model: str = "claude-opus-5-5"
    analyst_effort: str = "high"
    #: Shared with the dashboard's server (Next route /api/analist), which
    #: vouches for the business of the logged-in user. Empty: the routes
    #: refuse every request.
    analyst_proxy_secret: str = ""

    def model_for(self, channel: str) -> str:
        return self.voice_model if channel == "voice" else self.model

    def effort_for(self, channel: str) -> str:
        """Voice trades depth for latency; text channels can afford more."""
        return "low" if channel == "voice" else "medium"


settings = Settings()
