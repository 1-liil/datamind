import warnings
from pathlib import Path
from typing import Literal, Self

from pydantic import (
    AliasChoices,
    EmailStr,
    Field,
    HttpUrl,
    PostgresDsn,
    computed_field,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/app/core/config.py -> backend/app -> backend -> <repo root>
_ENV_FILE = Path(__file__).resolve().parents[3] / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # Use top level .env file (one level above ./backend/).
        # Resolved from this file's location, not the process CWD: a relative
        # "../.env" only resolves when the process happens to run inside
        # backend/, so running tests from the repo root failed with
        # "FIRST_SUPERUSER Field required" during import.
        env_file=_ENV_FILE,
        env_ignore_empty=True,
        extra="ignore",
    )
    API_V1_STR: str = "/api/v1"
    SECRET_KEY: str
    # 60 minutes * 24 hours * 8 days = 8 days
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 8
    FRONTEND_HOST: str = "http://localhost:5173"
    FASTAPI_ENV: Literal["development"] | None = None

    PROJECT_NAME: str
    SENTRY_DSN: HttpUrl | None = None
    DATABASE_URL: PostgresDsn

    # --- connection pool sizing (V1.2) -----------------------------------
    # Previously the pool used SQLAlchemy's hardcoded defaults (size 5,
    # overflow 10, timeout 30s) with no way to tune it per environment, so a
    # saturated pool could only be "fixed" by editing code. Bounds are enforced
    # by the validators below: an oversized pool turns a throughput problem
    # into a PostgreSQL max_connections outage.
    # `validation_alias` maps each field to an explicit DATAMIND_-prefixed env
    # var. A bare `POOL_SIZE` would be a very generic name to look up in the
    # process environment, and the app reads many unrelated vars.
    POOL_SIZE: int = Field(default=5, validation_alias=AliasChoices("DATAMIND_POOL_SIZE", "POOL_SIZE"))
    POOL_MAX_OVERFLOW: int = Field(default=10, validation_alias=AliasChoices("DATAMIND_POOL_MAX_OVERFLOW", "POOL_MAX_OVERFLOW"))
    POOL_TIMEOUT_S: float = Field(default=30.0, validation_alias=AliasChoices("DATAMIND_POOL_TIMEOUT_S", "POOL_TIMEOUT_S"))
    POOL_RECYCLE_S: int = Field(default=1800, validation_alias=AliasChoices("DATAMIND_POOL_RECYCLE_S", "POOL_RECYCLE_S"))

    @field_validator("POOL_SIZE")
    @classmethod
    def _check_pool_size(cls, v: int) -> int:
        if not 1 <= v <= 64:
            raise ValueError("POOL_SIZE must be within [1, 64]")
        return v

    @field_validator("POOL_MAX_OVERFLOW")
    @classmethod
    def _check_pool_overflow(cls, v: int) -> int:
        if not 0 <= v <= 64:
            raise ValueError("POOL_MAX_OVERFLOW must be within [0, 64]")
        return v

    @field_validator("POOL_TIMEOUT_S")
    @classmethod
    def _check_pool_timeout(cls, v: float) -> float:
        if not 0.1 <= v <= 300.0:
            raise ValueError("POOL_TIMEOUT_S must be within [0.1, 300]")
        return v

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def _use_psycopg_driver(cls, value: str | PostgresDsn) -> str:
        database_url = str(value)
        for scheme in ("postgres://", "postgresql://"):
            if database_url.startswith(scheme):
                return database_url.replace(scheme, "postgresql+psycopg://", 1)
        return database_url

    SMTP_TLS: bool = True
    SMTP_SSL: bool = False
    SMTP_PORT: int = 587
    SMTP_HOST: str | None = None
    SMTP_USER: str | None = None
    SMTP_PASSWORD: str | None = None
    EMAILS_FROM_EMAIL: EmailStr | None = None
    EMAILS_FROM_NAME: str | None = None

    @model_validator(mode="after")
    def _set_default_emails_from(self) -> Self:
        if not self.EMAILS_FROM_NAME:
            self.EMAILS_FROM_NAME = self.PROJECT_NAME
        return self

    EMAIL_RESET_TOKEN_EXPIRE_HOURS: int = 48

    @computed_field  # type: ignore[prop-decorator]
    @property
    def emails_enabled(self) -> bool:
        return bool(self.SMTP_HOST and self.EMAILS_FROM_EMAIL)

    EMAIL_TEST_USER: EmailStr = "test@example.com"
    FIRST_SUPERUSER: EmailStr
    FIRST_SUPERUSER_PASSWORD: str

    def _check_default_secret(self, var_name: str, value: str | None) -> None:
        if value == "changethis":
            message = (
                f'The value of {var_name} is "changethis", '
                "for security, please change it, at least for deployments."
            )
            if self.FASTAPI_ENV == "development":
                warnings.warn(message, stacklevel=1)
            else:
                raise ValueError(message)

    @model_validator(mode="after")
    def _enforce_non_default_secrets(self) -> Self:
        self._check_default_secret("SECRET_KEY", self.SECRET_KEY)
        for host in self.DATABASE_URL.hosts():
            self._check_default_secret("DATABASE_URL password", host["password"])
        self._check_default_secret(
            "FIRST_SUPERUSER_PASSWORD", self.FIRST_SUPERUSER_PASSWORD
        )

        return self


settings = Settings()  # type: ignore # ty: ignore[unused-ignore-comment]
