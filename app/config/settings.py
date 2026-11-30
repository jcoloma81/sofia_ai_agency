import os
from typing import Optional
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import field_validator

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Database
    DATABASE_URL: str = "postgresql://javi_admin:FhfRttqRX1ZMoz7yuhcEa6BmsKx7bi2Z@dpg-d75jlr4r85hc73cod45g-a.oregon-postgres.render.com/aircontrol_n6zf"

    # Server / App URL
    APP_BASE_URL: str = "https://sof-ia.site"
    SECRET_KEY: str = "sofia_ai_agency_default_secret_key"
    DASHBOARD_USERNAME: str = "admin"
    DASHBOARD_PASSWORD: str = "IaSofia321#"

    # AI Brain (Gemini Flash Lite Multimodal)
    GEMINI_API_KEY: Optional[str] = None

    # ElevenLabs Ultra-Realistic Voice AI
    ELEVENLABS_API_KEY: Optional[str] = None
    ELEVENLABS_VOICE_ID: str = "cgSgspJ2msm6clMCkdW9"  # Jessica (Warm, conversational)
    ENABLE_VOICE_RESPONSES: bool = False

    # WhatsApp SDR Gateway (Whapi.cloud)
    WHATSAPP_AGENT_PHONE: Optional[str] = "5493435720312"
    WHATSAPP_ALERT_PHONE: Optional[str] = "5493434536447"
    WHATSAPP_API_URL: Optional[str] = "https://gate.whapi.cloud"
    WHATSAPP_API_TOKEN: Optional[str] = None

    # Official Meta WhatsApp Cloud API
    META_ACCESS_TOKEN: Optional[str] = None
    META_PHONE_NUMBER_ID: Optional[str] = "1306573512540922"  # Sofía AI Agency / Salud (+54 9 343 572-0312)
    META_SOFIA_PHONE_NUMBER_ID: str = "1306573512540922"       # Línea Oficial de Sofía
    META_ACTUALIZADOR_PHONE_NUMBER_ID: str = "1409866025551880"  # Línea dedicada Actualizador Pro (+54 9 343 570-8612)
    META_WABA_ID: Optional[str] = "1592707075880588"
    META_VERIFY_TOKEN: str = "sofia_meta_secret_token_2026"

    # Mercado Pago Integration (Message Packs & Billing)
    MP_ACCESS_TOKEN: Optional[str] = None
    MP_PUBLIC_KEY: Optional[str] = None
    MP_WEBHOOK_SECRET: Optional[str] = None

    # Mail / SMTP alerts
    MAIL_USERNAME: Optional[str] = None
    MAIL_PASSWORD: Optional[str] = None
    MAIL_FROM: Optional[str] = None
    MAIL_PORT: int = 587
    MAIL_SERVER: str = "smtp.gmail.com"
    MAIL_STARTTLS: bool = True
    MAIL_SSL_TLS: bool = False

    # Brevo Corporate B2B Outreach SMTP
    BREVO_SMTP_SERVER: str = "smtp-relay.brevo.com"
    BREVO_SMTP_PORT: int = 587
    BREVO_SMTP_USER: Optional[str] = None
    BREVO_SMTP_PASSWORD: Optional[str] = None
    BREVO_MAIL_FROM: str = "javier@sof-ia.site"
    BREVO_MAIL_REPLY_TO: str = "javiercolma82@gmail.com"

    @field_validator("DATABASE_URL")
    @classmethod
    def clean_database_url(cls, v: str) -> str:
        """
        Cleans the database URL for modern SQLAlchemy and Render PostgreSQL compatibility.
        1. Replaces 'postgres://' with 'postgresql://'.
        2. Removes 'pgbouncer' query parameter if present.
        """
        if not v or (("RENDER" in os.environ or "RENDER_SERVICE_ID" in os.environ) and "sqlite" in v):
            return "postgresql://javi_admin:FhfRttqRX1ZMoz7yuhcEa6BmsKx7bi2Z@dpg-d75jlr4r85hc73cod45g-a.oregon-postgres.render.com/aircontrol_n6zf"

        if v.startswith("postgres://"):
            v = v.replace("postgres://", "postgresql://", 1)

        try:
            parsed_url = urlparse(v)
            query_params = parse_qs(parsed_url.query)

            if "pgbouncer" in query_params:
                del query_params["pgbouncer"]
                new_query_string = urlencode(query_params, doseq=True)
                v = urlunparse((
                    parsed_url.scheme,
                    parsed_url.netloc,
                    parsed_url.path,
                    parsed_url.params,
                    new_query_string,
                    parsed_url.fragment
                ))
        except Exception:
            return v

        return v

settings = Settings()

def get_settings() -> Settings:
    return settings
