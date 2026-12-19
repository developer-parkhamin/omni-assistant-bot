from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # App
    app_env: str = "production"
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    base_url: str = "http://localhost:8000"
    default_timezone: str = "Asia/Seoul"
    secondary_timezone: str = "Asia/Bangkok"
    log_level: str = "INFO"
    log_file_path: str = "data/logs/bot.log"

    # Security
    telegram_owner_ids: str = ""
    line_owner_ids: str = ""
    kakao_owner_ids: str = ""
    webhook_secret_token: str = "dev-secret-change-me"
    sms_webhook_secret: str = "dev-sms-secret"
    github_webhook_secret: str = "dev-github-secret"

    # Gemini API (google-genai >= 3.8.0)
    gemini_api_key: str = ""
    gemini_model_fast: str = "gemini-3.5-flash-lite"
    gemini_model_vision: str = "gemini-3.5-flash-lite"
    gemini_model_stt: str = "gemini-3.5-transcribe"
    bot_display_name: str = "박하민 AI 비서"
    google_sheets_webhook_url: str = ""
    google_calendar_webhook_url: str = ""

    # Database
    database_url: str = "sqlite+aiosqlite:///./data/omni_bot.db"

    # Telegram
    telegram_bot_token: str = ""
    telegram_mode: str = "polling"  # "polling" or "webhook"
    telegram_alert_chat_id: str = ""

    # LINE
    line_channel_access_token: str = ""
    line_channel_secret: str = ""

    # KakaoTalk
    kakao_skill_secret: str = ""
    kakao_notify_webhook_url: str = ""

    # Android SMS Gateway (Tasker / MacroDroid)
    sms_gateway_url: str = ""
    sms_gateway_token: str = ""

    # External Integrations
    exchange_rate_api_url: str = "https://open.er-api.com/v6/latest"
    weather_api_key: str = ""
    default_city: str = "Seoul"
    google_calendar_credentials_json: str = ""
    backup_target_dir: str = "./data/backups"
    monitor_urls: str = ""
    ssl_check_domains: str = ""
    wol_devices_json: str = "{}"

    plugins_config_path: str = "config/plugins.yaml"
    plugins_config: dict[str, dict[str, Any]] = Field(default_factory=dict)

    def load_plugins_config(self) -> dict[str, dict[str, Any]]:
        path = Path(self.plugins_config_path)
        if not path.exists():
            self.plugins_config = {}
            return self.plugins_config
        with path.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        self.plugins_config = raw.get("plugins", {})
        return self.plugins_config

    def is_plugin_enabled(self, plugin_id: str) -> bool:
        cfg = self.plugins_config.get(plugin_id, {})
        return bool(cfg.get("enabled", True))

    def get_plugin_cfg(self, plugin_id: str) -> dict[str, Any]:
        return self.plugins_config.get(plugin_id, {})

    def owner_set(self, platform: str) -> set[str]:
        raw_map = {
            "telegram": self.telegram_owner_ids,
            "line": self.line_owner_ids,
            "kakao": self.kakao_owner_ids,
        }
        raw = raw_map.get(platform.lower(), "")
        return {item.strip() for item in raw.split(",") if item.strip()}

    def parsed_wol_devices(self) -> dict[str, str]:
        try:
            return json.loads(self.wol_devices_json or "{}")
        except json.JSONDecodeError:
            return {}

    def parsed_monitor_urls(self) -> list[str]:
        return [u.strip() for u in self.monitor_urls.split(",") if u.strip()]

    def parsed_ssl_domains(self) -> list[str]:
        return [d.strip() for d in self.ssl_check_domains.split(",") if d.strip()]


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.load_plugins_config()
    return settings
