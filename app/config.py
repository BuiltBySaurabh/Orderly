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
