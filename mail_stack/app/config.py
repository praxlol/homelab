"""Settings, read from environment variables and Docker secrets."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _secret(name: str, required: bool = True) -> str:
    """Read a Docker secret from /run/secrets/<name> (or $<NAME>_FILE)."""
    path = os.environ.get(f"{name.upper()}_FILE", f"/run/secrets/{name}")
    p = Path(path)
    if p.is_file():
        return p.read_text().strip()
    if required:
        raise RuntimeError(f"Missing secret '{name}' (expected at {path})")
    return ""


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None or value == "":
        raise RuntimeError(f"Missing environment variable {name}")
    return value


@dataclass(frozen=True)
class Settings:
    # Mailbox (cPanel)
    imap_host: str
    imap_port: int
    imap_user: str
    imap_password: str
    mail_from_name: str
    drafts_folder: str  # empty = auto-detect via \Drafts flag

    # Google Drive: only files inside this folder (and its subfolders) can be attached
    drive_folder_id: str
    drive_sa_file: str

    # Public URL + Google sign-in for Claude
    base_url: str
    google_client_id: str
    google_client_secret: str
    allowed_email: str

    # Limits
    max_drafts_per_hour: int = 30
    max_attachment_mb: int = 20
    max_pdf_pages: int = 8


def load_settings() -> Settings:
    return Settings(
        imap_host=_env("IMAP_HOST"),
        imap_port=int(_env("IMAP_PORT", "993")),
        imap_user=_env("IMAP_USER"),
        imap_password=_secret("imap_password"),
        mail_from_name=os.environ.get("MAIL_FROM_NAME", ""),
        drafts_folder=os.environ.get("IMAP_DRAFTS_FOLDER", ""),
        drive_folder_id=_env("DRIVE_FOLDER_ID"),
        drive_sa_file=os.environ.get(
            "DRIVE_SA_FILE", "/run/secrets/drive_service_account.json"
        ),
        base_url=_env("BASE_URL").rstrip("/"),
        google_client_id=_env("GOOGLE_CLIENT_ID"),
        google_client_secret=_secret("google_client_secret"),
        allowed_email=_env("ALLOWED_EMAIL").strip().lower(),
        max_drafts_per_hour=int(os.environ.get("MAX_DRAFTS_PER_HOUR", "30")),
        max_attachment_mb=int(os.environ.get("MAX_ATTACHMENT_MB", "20")),
        max_pdf_pages=int(os.environ.get("MAX_PDF_PAGES", "8")),
    )
