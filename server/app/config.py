import logging
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(case_sensitive=False, extra='ignore')
    database_url: str = 'sqlite:////data/imun.db'
    jwt_secret: SecretStr = SecretStr('')
    jwt_issuer: str = 'imun-server'
    access_token_minutes: int = Field(default=60 * 24 * 14, ge=1, le=525600)
    request_timeout_seconds: float = Field(default=6.0, gt=0, le=30)
    register_enabled: bool = True
    max_favorites_per_user: int = Field(default=10000, ge=1)
    catalog_max_limit: int = Field(default=100, ge=1, le=100)

    @property
    def database_is_sqlite(self) -> bool:
        return self.database_url.startswith('sqlite')

    def validate_runtime(self) -> None:
        if len(self.jwt_secret.get_secret_value()) < 32:
            raise RuntimeError('Set JWT_SECRET to a random value of at least 32 characters')


def secret_value(value: SecretStr) -> str:
    return value.get_secret_value()


settings = Settings()
logging.getLogger('httpx').setLevel(logging.WARNING)
