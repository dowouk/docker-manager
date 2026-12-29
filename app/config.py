import logging
from functools import lru_cache
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

log = logging.getLogger(__name__)

# Sign-in page colour defaults, shared with the branding code (which must not import from here the other way).
SIGNIN_COLOUR_DEFAULTS = {"signin_bg": "#0b1220", "signin_colour_1": "#2496ed",
                          "signin_colour_2": "#38bdf8", "signin_colour_3": "#2dd4bf",
                          # Buttons across the dashboard: DOWO Purple, with white text
                          "accent": "#b04ad8", "on_accent": "#ffffff"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    server_name: str = "DOWO Docker Manager"
    public_url: str | None = None
    azure_tenant_id: str | None = None
    azure_client_id: str | None = None
    azure_client_secret: str | None = None
    session_secret: str | None = None  # accepted so 0.1 .env files validate; unused
    allowed_group_id: str | None = None
    allowed_emails: Annotated[list[str], NoDecode] = []
    check_interval_hours: float = 6
    compose_root: str = "/docker"
    mailcow_dir: str = "/opt/mailcow-dockerized"
    acs_connection_string: str | None = None
    digest_from: str | None = None
    digest_to: Annotated[list[str], NoDecode] = []
    digest_schedule: str = "0 8 * * MON"
    digest_when_none: bool = True
    tz: str = "Europe/London"
    registry_auth_file: str | None = None
    health_timeout_seconds: float = 300
    data_dir: str = "/data"
    secret_key_file: str | None = None
    # Lets the DOWO staff dashboard read the update counts; only ever set in the environment
    dashboard_token: str | None = Field(default=None, repr=False)
    # Sign-in options: set from the settings page, not the environment
    local_sign_in: bool = True
    hide_local_for_non_admins: bool = False
    gravatar: bool = True
    require_totp_admins: bool = True
    default_role: str = "viewer"
    # Checking options: set from the settings page, not the environment
    check_on_startup: bool = True
    random_delay_minutes: int = 0
    heartbeat_url: str | None = None
    layout_check: bool = False
    named_volumes_allowed: bool = False
    layout_allowlist: Annotated[list[str], NoDecode] = []
    prefetch_updates: bool = True
    unused_images_warn_gb: float = 10
    auto_delete_images: bool = False
    auto_delete_days: int = 3
    # Branding options: set from the settings page, not the environment
    accent: str = SIGNIN_COLOUR_DEFAULTS["accent"]
    on_accent: str = SIGNIN_COLOUR_DEFAULTS["on_accent"]
    signin_bg: str = SIGNIN_COLOUR_DEFAULTS["signin_bg"]
    signin_colour_1: str = SIGNIN_COLOUR_DEFAULTS["signin_colour_1"]
    signin_colour_2: str | None = SIGNIN_COLOUR_DEFAULTS["signin_colour_2"]
    signin_colour_2_at: int = 50
    signin_colour_3: str = SIGNIN_COLOUR_DEFAULTS["signin_colour_3"]
    signin_headline_1: str = "Every container."
    signin_headline_2: str = "Always up to date."
    signin_tagline: Annotated[list[str], NoDecode] = [
        "Updates for this server, in one place.", "What's new, what changed and what's next."]
    signin_footer: str | None = "DOWO Docker Manager"

    @field_validator("allowed_emails", "digest_to", "layout_allowlist", mode="before")
    @classmethod
    def _split_commas(cls, value):
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("dashboard_token")
    @classmethod
    def _valid_dashboard_token(cls, value):
        value = (value or "").strip()
        if value and len(value) < 32:
            raise ValueError("DASHBOARD_TOKEN must be at least 32 characters")
        return value or None

    @field_validator("signin_tagline", mode="before")
    @classmethod
    def _split_lines(cls, value):
        if isinstance(value, str):
            return [line.strip() for line in value.splitlines() if line.strip()]
        return value

    @field_validator("default_role", mode="after")
    @classmethod
    def _known_default_role(cls, value):
        if value not in ("pending", "viewer", "operator", "admin_legacy"):
            log.warning("Ignoring unknown default role %r; using viewer", value)
            return "viewer"
        return value

    @property
    def entra_enabled(self) -> bool:
        # No public address, no sign-in: the redirect URI is never taken from request headers.
        return bool(self.public_url and self.azure_tenant_id and self.azure_client_id
                    and self.azure_client_secret)


@lru_cache
def get_settings() -> Settings:
    return Settings()
