from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    oracle_host: str = ""
    oracle_port: int = 1521
    oracle_service_name: str = ""
    oracle_user: str = ""
    oracle_password: str = ""

    read_only: bool = True

    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.6-flash"

    @property
    def oracle_dsn(self) -> str:
        return f"{self.oracle_host}:{self.oracle_port}/{self.oracle_service_name}"


settings = Settings()
