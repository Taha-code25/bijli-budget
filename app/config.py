"""App settings, loaded from environment variables / .env."""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

# Example values from .env.example / old defaults. Never acceptable in production.
_PLACEHOLDERS = {"", "change-me", "change-me-too", "pick-any-random-string", "pick-another-random-string"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Environment ---
    app_env: str = "development"        # development | production  (production enforces every check below)

    # --- Database ---
    database_url: str = "sqlite:///./bijli.db"

    # --- Encryption at rest ---
    # DATA_KEY: Fernet key(s) that encrypt phone numbers. Comma-separate to rotate: "new,old"
    # (new data uses the first key; old data still decrypts with the others).
    # INDEX_KEY: HMAC key for looking users up by phone number without storing it in plain text.
    # Generate both with:  python -m app.crypto
    data_key: str = ""
    index_key: str = ""

    # --- WhatsApp Cloud API (Meta) ---
    whatsapp_token: str = ""            # permanent / system-user access token
    whatsapp_phone_number_id: str = ""  # from Meta app > WhatsApp > API Setup
    whatsapp_verify_token: str = "change-me"  # any string; must match Meta webhook config
    whatsapp_app_secret: str = ""       # verifies X-Hub-Signature-256 (empty = skip, development only)
    whatsapp_api_version: str = "v21.0"

    # --- Vision LLM for bill OCR ---
    ocr_provider: str = "gemini"        # gemini | openai | anthropic
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.1-flash-lite"
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-haiku-4-5"

    # --- Jobs (called by n8n) ---
    job_token: str = "change-me-too"    # n8n sends this as X-Job-Token

    # --- Abuse limits (each one protects your OCR quota / WhatsApp costs) ---
    max_messages_per_minute: int = 20   # per WhatsApp number; extra messages are dropped silently
    max_bill_photos_per_day: int = 6    # per user
    max_ocr_calls_per_day: int = 500    # whole service
    max_webhook_bytes: int = 256 * 1024 # Meta payloads are a few KB

    # --- Product defaults ---
    city_lat: float = 24.8607           # Karachi
    city_lon: float = 67.0011
    default_threshold_units: int = 200  # protected-consumer limit
    safety_margin_units: int = 8        # aim this far below the threshold
    tariff_file: str = "app/data/tariff.json"
    use_live_weather: bool = True       # Open-Meteo, free, no key

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"

    def security_problems(self) -> list[str]:
        """Misconfigurations that make the service unsafe to run with real users."""
        p: list[str] = []
        if not self.data_key or not self.index_key:
            p.append("DATA_KEY and INDEX_KEY must be set (generate with: python -m app.crypto)")
        elif len(self.index_key) < 32:
            p.append("INDEX_KEY must be at least 32 characters")
        if self.job_token in _PLACEHOLDERS or len(self.job_token) < 32:
            p.append("JOB_TOKEN must be a random string of at least 32 characters")
        if self.whatsapp_verify_token in _PLACEHOLDERS or len(self.whatsapp_verify_token) < 24:
            p.append("WHATSAPP_VERIFY_TOKEN must be a random string of at least 24 characters")
        if not self.whatsapp_app_secret:
            p.append("WHATSAPP_APP_SECRET must be set, or anyone can post fake messages to /webhook")
        if not self.whatsapp_token or not self.whatsapp_phone_number_id:
            p.append("WHATSAPP_TOKEN and WHATSAPP_PHONE_NUMBER_ID must be set")
        if self.database_url.startswith("sqlite"):
            p.append("DATABASE_URL must point to Postgres, not SQLite")
        key = {"gemini": self.gemini_api_key, "openai": self.openai_api_key,
               "anthropic": self.anthropic_api_key}.get(self.ocr_provider.lower())
        if not key:
            p.append(f"API key for OCR_PROVIDER={self.ocr_provider} is missing")
        return p


@lru_cache
def get_settings() -> Settings:
    return Settings()
