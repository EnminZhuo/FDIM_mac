"""Application configuration for FDIM FM-01."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[3]


class FDIMSettings(BaseSettings):
    """Runtime settings with safe offline-first defaults."""

    model_config = SettingsConfigDict(
        env_prefix="FDIM_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Persistence (SQLite default, dialect-neutral for PostgreSQL asyncpg)
    database_url: str = Field(
        default="sqlite+aiosqlite:///./fdim_local.db",
        description="SQLAlchemy async database URL.",
    )

    # Asset directories
    skills_dir: Path = Field(default=PROJECT_ROOT / "skills")
    seed_data_dir: Path = Field(default=PROJECT_ROOT / "data" / "seed")

    # Model & retrieval backend mode
    llm_backend: Literal["mock", "openai_compatible"] = Field(default="mock")
    llm_base_url: str = Field(default="http://localhost:8000/v1")
    llm_model_name: str = Field(default="mock-thoracic-reasoner")
    m1_model_name: str = Field(default="mock-qwen35-9b-lora")
    llm_api_key: str | None = Field(default=None)

    # Harness budget, timeouts, and retry limits
    max_context_bytes: int = Field(default=120_000, gt=0)
    llm_connect_timeout_seconds: float = Field(default=10.0, gt=0)
    llm_read_timeout_seconds: float = Field(default=30.0, gt=0)
    llm_wall_clock_timeout_seconds: float = Field(default=90.0, gt=0)
    llm_max_transport_retries: int = Field(default=2, ge=0)
    his_max_transport_retries: int = Field(default=2, ge=0)
    schema_max_repair_attempts: int = Field(default=1, ge=0)
    per_max_iterations: int = Field(default=12, gt=0)

    # M6 Agentic RAG loop guardrails
    m6_max_rounds: int = Field(default=3, ge=1)
    m6_max_queries_per_round: int = Field(default=2, ge=1)
    m6_top_k: int = Field(default=5, ge=1)


@lru_cache(maxsize=1)
def get_settings() -> FDIMSettings:
    """Return cached runtime settings."""
    return FDIMSettings()
