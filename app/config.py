from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ENV_CONFIG = SettingsConfigDict(
    env_file=".env", env_file_encoding="utf-8", extra="ignore"
)


class Settings(BaseSettings):
    model_config = ENV_CONFIG

    postgres_host: str
    postgres_port: int = Field(ge=1, le=65535)
    postgres_db: str
    postgres_user: str
    postgres_password: SecretStr


class AuthSettings(BaseSettings):
    model_config = ENV_CONFIG

    auth_jwt_secret: SecretStr = Field(min_length=64)


class PaymentSettings(BaseSettings):
    model_config = ENV_CONFIG

    payment_webhook_secret: SecretStr = Field(min_length=64)


class JobSettings(BaseSettings):
    model_config = ENV_CONFIG

    celery_broker_url: str = "redis://127.0.0.1:6379/0"
    invoice_directory: Path = Path(".orderly-data/invoices")
    smtp_host: str = "127.0.0.1"
    smtp_port: int = Field(default=1025, ge=1, le=65535)
    smtp_from: str = "orders@orderly.example"


class CacheSettings(BaseSettings):
    model_config = ENV_CONFIG

    catalog_cache_enabled: bool = False
    catalog_cache_url: str = "redis://127.0.0.1:16379/0"
    catalog_cache_ttl_seconds: int = Field(default=60, ge=1, le=300)
