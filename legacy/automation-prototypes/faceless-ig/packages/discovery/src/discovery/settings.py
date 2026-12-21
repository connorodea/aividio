from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    ig_scraper_api_url: str = "http://localhost:8000"
    ig_scraper_api_proxy_secret: str = "local-dev-secret"
    rapidapi_key: str = ""

    scrape_do_api_token: str = ""

    database_url: str = "postgresql://faceless:faceless@localhost:5433/faceless_ig"

    log_level: str = "INFO"


settings = Settings()
