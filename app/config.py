from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./tomato.db"
    jwt_secret: str = "dev-only-change-this-secret"
    jwt_ttl_seconds: int = 86_400
    eval_actors_enabled: bool = False
    webhook_secret: str = "whsec_aiopen_r2_test"
    webhook_tolerance_seconds: int = 300
    dispatch_radius_km: float = 5.0
    dispatch_retry_seconds: int = 5
    start_dispatch_worker: bool = True
    vercel_queue_enabled: bool = False
    admin_token: str = ""


settings = Settings()
