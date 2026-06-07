from pydantic_settings import BaseSettings


class settings_model(BaseSettings):
    database_url: str = "sqlite:///./transcribify.db"
    secret_key: str = "change-me-in-production"
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24
    groq_api_key: str = ""
    openrouter_api_key: str = ""
    audio_limit_seconds: int = 30 * 60  # 1800 sec=30min

    model_config = {"env_file": ".env"}


settings = settings_model()