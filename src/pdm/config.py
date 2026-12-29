"""Settings loaded from environment variables and an optional .env file at the repo root.

Secrets (OpenRouter keys, the Gmail app password) live only in .env, which is
gitignored. See .env.example for every setting.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"
RUNTIME_DIR = DATA_DIR / "runtime"  # sqlite db, telemetry snapshots (gitignored)


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Minimal .env reader: KEY=VALUE lines, # comments, optional quotes. Never overrides real env."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if val[:1] in ('"', "'"):
            val = val[1:].split(val[0], 1)[0]
        else:
            val = val.split(" #", 1)[0].strip()  # inline comment
        os.environ.setdefault(key, val)


load_dotenv()


def env(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


def env_list(key: str, default: str = "") -> list[str]:
    return [x.strip() for x in env(key, default).split(",") if x.strip()]


def env_bool(key: str, default: bool = False) -> bool:
    v = env(key)
    return default if v == "" else v.lower() in ("1", "true", "yes", "on")


def load_json(name: str, default):
    p = CONFIG_DIR / name
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return default


class Settings:
    # simulation
    tick_seconds = float(env("TICK_SECONDS", "1"))
    n_machines = int(env("N_MACHINES", "8"))
    # data source: "sim" (built-in simulator) or "live" (HTTP /api/ingest + files in PDM_LIVE_DIR)
    data_source = env("PDM_DATA_SOURCE", "sim").strip().lower()
    live_dir = env("PDM_LIVE_DIR", str(DATA_DIR / "live"))
    # OpenRouter (chat assistant)
    openrouter_keys = env_list("OPENROUTER_API_KEYS") or env_list("OPENROUTER_API_KEY")
    openrouter_models = env_list(
        "OPENROUTER_MODELS",
        "google/gemma-4-31b-it:free,nvidia/nemotron-3.5-super-vl:free,meta/muse-ember-1.1:free,openrouter/free")
    openrouter_url = env("OPENROUTER_URL", "https://openrouter.ai/api/v1/chat/completions")
    # Email (OTP + critical alerts) via Gmail SMTP with an App Password
    smtp_host = env("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(env("SMTP_PORT", "465"))
    smtp_user = env("SMTP_USER", "")
    smtp_password = env("SMTP_PASSWORD", "")
    mail_from_name = env("MAIL_FROM_NAME", "Fore-Sense · Fab Monitoring")
    # HTTPS mail transports (work where SMTP ports are blocked, e.g. Render free plan, campus Wi-Fi)
    gmail_relay_url = env("GMAIL_RELAY_URL", "")  # Google Apps Script web app (scripts/gmail_relay.gs)
    gmail_relay_secret = env("GMAIL_RELAY_SECRET", "")
    brevo_api_key = env("BREVO_API_KEY", "")
    mail_from = env("MAIL_FROM", "") or env("SMTP_USER", "")  # sender address for Brevo
    email_critical_alerts = env_bool("EMAIL_CRITICAL_ALERTS", True)
    # Auth
    live_incidents_per_day = float(env("LIVE_INCIDENTS", "2"))  # spontaneous serious incidents in the live demo
    auto_dispatch = env_bool("AUTO_DISPATCH", True)  # request technicians automatically
    admin_otp = env_bool("ADMIN_OTP", False)  # true = Plant Manager needs an emailed code; false = one-click sign-in
    dev_otp = env_bool("PDM_DEV_OTP", False)  # print OTP to server log when email isn't configured
    session_hours = float(env("SESSION_HOURS", "8"))
    otp_minutes = float(env("OTP_MINUTES", "5"))

    @property
    def mail_transport(self) -> str | None:
        if self.gmail_relay_url and self.gmail_relay_secret:
            return "gmail-relay"
        if self.brevo_api_key and self.mail_from:
            return "brevo"
        if self.smtp_user and self.smtp_password:
            return "smtp"
        return None

    @property
    def email_configured(self) -> bool:
        return self.mail_transport is not None


settings = Settings()
