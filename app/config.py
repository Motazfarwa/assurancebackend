from pathlib import Path
import json
import secrets
from typing import Annotated, Any

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    database_url: str | None = None
    # Agency (offline) mode: the online database (Render, OVH...) the sync worker replicates with, the frontend build this server
    # serves at "/", and how often the worker syncs. All unset on the online server itself.
    remote_database_url: str | None = None
    frontend_dir: str | None = None
    sync_interval_seconds: int = 15
    db_schema: str = "dbo"
    db_table: str = "Sinistre"
    db_client_table: str = "TClient"
    db_user_table: str = "RUtilisateur_Depot"
    db_prestataire_table: str = "TPrestataire"
    db_prestataire_branch_table: str = "RPrestataireBranche"
    db_prestataire_company_table: str = "RPrestataireCompagnie"
    db_family_prestataire_table: str = "TFamille_Prestataire"
    db_region_table: str = "TRegion"
    db_company_table: str = "TCompagnie"
    db_branch_type_table: str = "TType_Branche"
    db_branch_table: str = "TBranche"
    db_document_table: str = "TDocument"
    db_unpaid_table: str = "TTempEtatImpaye"
    # AI assistant (set ANTHROPIC_API_KEY on the server; ASSISTANT_MODEL overrides the model).
    anthropic_api_key: str | None = None
    # Free alternative for reading scanned files only (Google AI Studio key); GEMINI_MODEL can be changed if Google renames it.
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.8-flash"  # gemini-2.5-flash is closed to new keys (Google's advice: gemini-3.8-flash)
    # Optional second model, asked when the first one stays overloaded ("high demand") after the retries.
    gemini_fallback_model: str | None = None
    # Free OCR (https://ocr.space/ocrapi/freekey): "helloworld" is a shared test key, set OCR_SPACE_API_KEY for your own.
    ocr_space_api_key: str = "helloworld"
    # OCR of printed AND handwritten text (Azure AI Vision "Read", free tier F0: 5 000 pages a month): the resource's
    # endpoint (https://<name>.cognitiveservices.azure.com) and key. Unset: documents are read by OCR in the browser.
    azure_vision_endpoint: str | None = None
    azure_vision_key: str | None = None
    assistant_model: str = "claude-opus-5-5"
    # "Journal du jour": the reports of the employees go to the administrator's WhatsApp. ADMIN_WHATSAPP_NUMBER is the
    # default number (the administrator can set it in the module). WhatsApp Business Cloud API (optional, Meta): with
    # WHATSAPP_TOKEN and WHATSAPP_PHONE_NUMBER_ID the server sends the report itself; WHATSAPP_TEMPLATE is an approved
    # template with one body parameter. Without them, the employee sends the written report with a wa.me link.
    admin_whatsapp_number: str | None = None
    whatsapp_token: str | None = None
    whatsapp_phone_number_id: str | None = None
    whatsapp_template: str | None = None
    whatsapp_template_language: str = "fr"
    # Mémoire de règlement sent to a client: WHATSAPP_MEMOIRE_TEMPLATE is an approved template whose header is a DOCUMENT
    # (the PDF) and whose body has one parameter (the message). Meta only lets a business write first with a template;
    # without it the PDF goes as a plain document, which Meta delivers only within 24 h of the client's last message.
    whatsapp_memoire_template: str | None = None
    # WhatsApp robot (free, unofficial): the agency's WhatsApp linked like WhatsApp Web, from Administration -> WhatsApp.
    # Its session is kept in DATABASE_URL (tables whatsmeow_* of the public schema) unless WHATSAPP_ROBOT_DATABASE_URL is set.
    whatsapp_robot_database_url: str | None = None
    # "Journal du jour": each submitted day is also emailed to the administrator (JOURNAL_REPORT_EMAIL, or the address set in
    # the module). Sending: SMTP (SMTP_HOST, SMTP_PORT 587 STARTTLS or 465 SSL, SMTP_USER, SMTP_PASSWORD, SMTP_FROM; for Gmail
    # an "app password"), or the Brevo API (BREVO_API_KEY, over HTTPS, for hosts that block the SMTP ports).
    journal_report_email: str = "farwamotez@gmail.com"
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None
    # the address each agency's mémoires de règlement are emailed from (else SMTP_FROM); with Brevo, a validated sender
    smtp_from_tunis: str | None = "contact@assurance.tn"
    smtp_from_hammamet: str | None = None
    brevo_api_key: str | None = None
    # Predefined administrator, authenticated without the user table (override with ADMIN_PASSWORD).
    admin_username: str = "admin"
    admin_password: str = "123"
    # where the predefined administrator's login code is sent (override with ADMIN_EMAIL)
    admin_email: str = "wj@assurances.tn"
    # Double authentication (code sent by email at the first connection of an account on a browser). Off for now: the login
    # is the password only. To turn it on (production): set LOGIN_EMAIL_CODE=true on Render, or change False to True here.
    login_email_code: bool = False
    auth_secret_key: str = Field(default_factory=lambda: secrets.token_urlsafe(48))
    # CORS_ORIGINS: the extra sites allowed to call the API, as a JSON list (["https://a.tn", "https://b.tn"]) or simply
    # separated by commas or spaces (https://a.tn,https://b.tn); a malformed value no longer stops the server.
    cors_origins: Annotated[list[str], NoDecode] = ["http://localhost:3000", "http://127.0.0.1:3000"]

    @field_validator("cors_origins", mode="before")
    @classmethod
    def read_cors_origins(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        text = value.strip()
        if text.startswith("["):
            try:
                return [str(item).strip() for item in json.loads(text) if str(item).strip()]
            except ValueError:
                text = text.strip("[]")
        return [item.strip().strip("'\"").rstrip("/") for item in text.replace(",", " ").split() if item.strip().strip("'\"")]

    @field_validator("auth_secret_key")
    @classmethod
    def validate_auth_secret_key(cls, value: str) -> str:
        if len(value) < 32 or value == "replace_with_a_long_random_secret":
            raise ValueError("AUTH_SECRET_KEY must be at least 32 characters and randomly generated")
        return value

    model_config = SettingsConfigDict(env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore")


settings = Settings()



