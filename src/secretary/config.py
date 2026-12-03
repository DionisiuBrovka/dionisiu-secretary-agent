from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class PeerSettings(BaseModel):
    url: str
    bearer_token: SecretStr = SecretStr("")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, extra="ignore"
    )
    app_name: str = "dionisiu-secretary"
    app_host: str = "127.0.0.1"
    app_port: int = Field(8100, ge=1, le=65535)
    app_public_url: str = "http://localhost:8100"
    app_env: Literal["production", "development", "test"] = "production"
    app_timezone: str = "Europe/Minsk"
    app_content_dir: Path = Path("profile")
    auth_enabled: bool = True
    auth_pin_hash: SecretStr = SecretStr("")
    auth_bearer_token: SecretStr = SecretStr("")
    auth_token_ttl_seconds: int = Field(3600, gt=0)
    auth_max_attempts: int = Field(5, ge=1, le=50)
    auth_attempt_window_seconds: int = Field(900, gt=0)
    auth_allow_pin: bool = False

    a2a_peers: dict[str, PeerSettings] = Field(default_factory=dict)

    llm_base_url: str = "https://knorina-universal-v1.matafata.xyz/v1"
    llm_api_key: SecretStr = SecretStr("")
    llm_fast_model: str = "knorina/fast"
    llm_deep_model: str = "knorina/deep"
    llm_routing_enabled: bool = True
    llm_deep_pattern: str = r"(?i)анализ|сводк|сопостав|отч[её]т|планирован|расписание|спланир|сравни|briefing|review|plan|analy[sz]|report|compare"
    llm_temperature: float = Field(0.2, ge=0, le=2)
    llm_context_window: int = Field(262144, ge=4096)
    llm_fast_max_output_tokens: int = Field(8192, gt=0)
    llm_deep_max_output_tokens: int = Field(32768, gt=0)
    llm_timeout_seconds: float = Field(120, gt=0)
    llm_max_retries: int = Field(3, ge=0)
    llm_max_tool_calls: int = Field(20, ge=1, le=100)
    llm_uses_max_completion_tokens: bool = True

    google_client_id: str = ""
    google_client_secret: SecretStr = SecretStr("")
    google_redirect_uri: str = "http://127.0.0.1:8765/"
    google_account_email: str = ""
    google_token_encryption_key: SecretStr = SecretStr("")
    google_timeout_seconds: float = Field(25, gt=0)
    gmail_enabled: bool = True
    calendar_enabled: bool = True
    calendar_management_enabled: bool = False
    tasks_enabled: bool = False
    tasks_read_only: bool = False
    google_tasks_list_id: str = "@default"
    google_calendar_id: str = "primary"

    memory_enabled: bool = True
    memory_db_path: Path = Path("data/memory.sqlite3")
    checkpoint_db_path: Path = Path("data/checkpoints.sqlite3")
    audit_db_path: Path = Path("data/audit.sqlite3")
    control_db_path: Path = Path("data/control.sqlite3")
    memory_search_limit: int = Field(20, ge=1, le=100)
    schedules_enabled: bool = True
    schedule_path: Path | None = None
    schedule_poll_seconds: int = Field(30, ge=5, le=3600)
    confirm_email_send: bool = True
    confirm_external_invitations: bool = True
    confirm_destructive_actions: bool = True
    allow_permanent_delete: bool = False
    confirmation_ttl_seconds: int = Field(900, gt=0)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    audit_enabled: bool = True
    telemetry_enabled: bool = False

    @model_validator(mode="after")
    def validate_settings(self):
        import re
        from urllib.parse import urlsplit

        ZoneInfo(self.app_timezone)
        re.compile(self.llm_deep_pattern)
        url = urlsplit(self.app_public_url)
        if (
            url.scheme not in {"https", "http"}
            or not url.hostname
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
            or url.username
        ):
            raise ValueError("APP_PUBLIC_URL must be an HTTP(S) origin")
        for name, peer in self.a2a_peers.items():
            remote = urlsplit(peer.url)
            if (
                not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name)
                or not remote.hostname
                or remote.username
                or remote.query
                or remote.fragment
                or (
                    remote.scheme != "https"
                    and not (
                        remote.scheme == "http"
                        and remote.hostname in {"localhost", "127.0.0.1", "::1"}
                    )
                )
            ):
                raise ValueError(
                    "A2A peers require a configured HTTPS endpoint or loopback HTTP"
                )
        if not self.auth_enabled and self.app_env != "test":
            raise ValueError("Authentication may only be disabled in tests")
        if (
            self.app_env == "production"
            and url.scheme != "https"
            and url.hostname not in {"localhost", "127.0.0.1", "::1"}
        ):
            raise ValueError("Public production URLs require HTTPS")
        token = self.auth_bearer_token.get_secret_value()
        if token and (
            len(token) < 32 or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)
        ):
            raise ValueError("Use a strong URL-safe static Bearer token")
        if self.llm_fast_max_output_tokens >= self.llm_context_window or (
            self.llm_routing_enabled
            and self.llm_deep_max_output_tokens >= self.llm_context_window
        ):
            raise ValueError("Output token budget must be below the context window")
        if len(set(self.databases.values())) != len(self.databases):
            raise ValueError("Database paths must be distinct")
        return self

    @property
    def databases(self):
        return {
            name: getattr(self, f"{name}_db_path")
            for name in ("memory", "checkpoint", "audit", "control")
        }
