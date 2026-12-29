from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # App
    app_name: str = "VasoolKaro API"
    environment: str = "development"  # development | production

    # Database
    database_url: str = "postgresql+psycopg://vasoolkaro:vasoolkaro@localhost:5432/vasoolkaro"
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_pool_timeout_seconds: int = 30
    db_pool_recycle_seconds: int = 1800
    db_connect_timeout_seconds: int = 10

    # Auth
    jwt_secret: str = "dev-secret-change-me"
    jwt_algorithm: str = "HS256"
    jwt_issuer: str = "vasoolkaro"
    jwt_audience: str = "vasoolkaro-api"
    jwt_secret_previous: str | None = None  # previous key for kid-based rotation
    access_token_ttl_seconds: int = 900
    refresh_token_ttl_seconds: int = 60 * 60 * 24 * 30
    password_reset_ttl_seconds: int = 3600

    # Internal service token for /internal endpoints (worker dispatch)
    internal_service_token: str = "dev-internal-token"

    # Push (Web Push); delivery is a no-op unless keys are configured
    push_vapid_public_key: str | None = None
    push_vapid_private_key: str | None = None
    push_vapid_subject: str = "mailto:ops@vasoolkaro.example"

    # Email; sending is a no-op unless SMTP is configured
    email_smtp_url: str | None = None
    email_from: str = "no-reply@vasoolkaro.example"

    # Abuse controls
    receipt_submit_rate_limit: int = 12
    receipt_review_threshold_cents: int = 500_000
    receipt_submit_window_seconds: int = 3600
    rate_limit_retention_seconds: int = 86_400 * 7  # sweep events older than this; >= largest window
    login_rate_limit: int = 10
    login_window_seconds: int = 900
    referral_invite_cap: int = 20
    referral_bonus_cents: int = 500
    payout_minimum_cents: int = 500

    # Trusted reverse proxies for X-Forwarded-* (ProxyHeadersMiddleware); never '*' in production.
    trusted_proxy_hosts: list[str] = ["127.0.0.1", "::1"]

    # CORS
    cors_origins: list[str] = [
        "http://localhost:3000",
        "http://localhost:4200",
        "http://localhost:8081",
        "http://localhost:19006",
        "http://127.0.0.1:4200",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:8081",
    ]

    # Avatars
    avatar_max_bytes: int = 2 * 1024 * 1024
    avatar_dir: str = "data/avatars"

    # Receipt evidence images (stored on disk via storage abstraction)
    receipt_image_max_bytes: int = 10 * 1024 * 1024
    receipt_image_dir: str = "data/receipt_images"
    submission_image_max_bytes: int = 8 * 1024 * 1024

    # Retention windows for operational/audit data (days; rate-limit events use
    # rate_limit_retention_seconds above).
    audit_log_retention_days: int = 365
    audit_meta_retention_days: int = 365
    audit_alert_retention_days: int = 365
    session_retention_days: int = 30
    password_reset_token_retention_days: int = 7

    # Outbound SMTP socket timeout (seconds) for recovery emails; bounds worker
    # occupancy when the mail server is unreachable.
    smtp_send_timeout_seconds: int = 10


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    if settings.environment == "production":
        insecure = {
            "jwt_secret": (settings.jwt_secret, "dev-secret-change-me"),
            "internal_service_token": (settings.internal_service_token, "dev-internal-token"),
        }
        for name, (value, dev_default) in insecure.items():
            if not value or value == dev_default:
                raise RuntimeError(f"{name} must be set to a strong value in production (refusing the development default).")
    return settings
