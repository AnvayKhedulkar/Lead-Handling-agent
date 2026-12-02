"""Load application settings from the environment and local .env file.
Keep credentials out of settings representations and application logs.
"""

from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    openrouter_api_key: SecretStr = SecretStr("")
    llm_base_url: str = "https://openrouter.ai/api/v1"
    llm_model: str = "nvidia/nemotron-3-ultra-550b-a55b:free"
    business_name: str = ""
    owner_name: str = ""
    gupshup_api_key: SecretStr = SecretStr("")
    gupshup_app_name: str = ""
    gupshup_source_number: str = ""
    gupshup_api_url: str = "https://api.gupshup.io/wa/api/v1/msg"
    gupshup_template_api_url: str = "https://api.gupshup.io/wa/api/v1/template/msg"
    webhook_token: SecretStr = SecretStr("")
    admin_token: SecretStr = SecretStr("")
    dry_run: bool = True
    debounce_seconds: float = 3
    max_debounce_seconds: float = 10
    handoff_hours: int = 48
    max_replies_per_hour: int = 30
    alert_channels: str = "email"
    owner_numbers: str = ""
    owner_alert_template_id: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    alert_email_to: str = ""
    data_dir: Path = Path("data")
    inventory_dir: Path | None = None
    inventory_source: Literal["json", "excel"] = "json"
    inventory_excel_path: Path = Path("data/inventory.xlsx")
    public_base_url: str = ""
    log_level: str = "INFO"

    @property
    def outbox_path(self) -> Path:
        return self.data_dir / "dry_run_outbox.jsonl"

    @property
    def brochures_dir(self) -> Path:
        return self.data_dir / "brochures"
