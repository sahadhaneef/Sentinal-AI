"""Sentinel AI Backend ? Core Configuration."""

from __future__ import annotations

import secrets
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]
DB_PATH = (BASE_DIR / "sentinel.db").as_posix()
WORKSPACE_PATH = (BASE_DIR / "demo_app" / "workspace").as_posix()
ARTIFACT_STORE_PATH = (BASE_DIR / "artifact_store").as_posix()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", extra="ignore")

    app_env: str = "development"
    secret_key: str = Field(default_factory=lambda: secrets.token_urlsafe(32))
    session_max_age_seconds: int = 86400
    cors_allow_origin: str = "http://localhost:5173"

    # Prototype accounts are supplied through the environment. Roles are fixed here,
    # never accepted from login request data. Empty defaults disable login.
    reviewer_username: str = ""
    reviewer_password: str = ""
    operator_username: str = ""
    operator_password: str = ""
    admin_username: str = ""
    admin_password: str = ""
    development_auto_reviewer_session: bool = False

    database_url: str = f"sqlite+aiosqlite:///{DB_PATH}"

    demo_app_id: str = "app_demo"
    demo_workspace_path: str = WORKSPACE_PATH
    artifact_store_path: str = ARTIFACT_STORE_PATH

    llm_provider: str = "stub"
    diagnosis_worker_entrypoint: str | None = None
    repair_snapshot_policy_entrypoint: str | None = None
    require_trusted_diagnosis: bool = False
    controlled_apply_enabled: bool = False

    agent_timeout_seconds: int = 120
    diagnosis_stage_timeout_seconds: int = 120
    diagnosis_llm_timeout_seconds: float = 30.0
    max_candidate_revisions: int = 2
    monitoring_interval_seconds: int = 5

    log_level: str = "INFO"
    log_format: str = "json"

    @field_validator("secret_key")
    @classmethod
    def require_session_signing_key(cls, value: str) -> str:
        if len(value) < 32:
            raise ValueError("SECRET_KEY must contain at least 32 characters.")
        return value

    @property
    def is_development(self) -> bool:
        return self.app_env == "development"


@lru_cache
def get_settings() -> Settings:
    return Settings()
