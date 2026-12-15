from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings, read from environment variables or a local .env file."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    host: str = "0.0.0.0"
    port: int = 8000

    # Front door identity, as `describe` reports it.
    harness_name: str = "trp2-delivery-harness"
    harness_version: str = "0.1.0"
    repo_url: str = ""

    # The endpoint's signing secret (whsec_...), shown once when the endpoint is
    # registered in Sim Hours. Empty means signatures are not checked: local use only.
    frontdoor_signing_secret: str = ""

    # Where the SQLite state lives (git-ignored).
    db_path: str = "data/harness.db"

    # How long deliver waits for the app before answering "deferred".
    # The contract default deadline is 60 s; keep a margin.
    deliver_timeout_s: float = 45.0

    # Pause between re-runs of a delivery after a passing service error (e.g. help desk 503).
    delivery_retry_pause_s: float = 10.0

    # Public https address of this server (for the release record and webhooks).
    public_base_url: str = ""

    # Discovery: ask each of the client's people one question when an order arrives.
    ask_people: bool = True

    # Seconds between polls of pending approvals (a fallback for lost webhooks).
    approval_poll_s: float = 20.0

    anthropic_api_key: str = ""


settings = Settings()
