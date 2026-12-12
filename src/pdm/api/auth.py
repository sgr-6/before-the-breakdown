"""Roles and sign-in.

Technician: opens the dashboard without signing in and sees what is needed to
repair and maintain tools (machine status, alerts, work orders, preventive
playbooks, sensor data). No costs, no planning money, no admin controls.

Admin: chooses a position (Plant Manager, General Manager, ...). A 6-digit one-time
code is emailed to the address registered for that position (config/admins.json).
Security:
  * codes stored only as salted SHA-256 hashes, expire after OTP_MINUTES, single use
  * max 5 wrong attempts per code, then the code is void
  * rate limit: one code per position every 30 s, max 5 per 15 min
  * sessions are random 256-bit tokens in an HttpOnly, SameSite=Strict cookie
  * every sign-in and admin action goes to the audit log
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import smtplib
import threading
import time

from fastapi import HTTPException, Request

from pdm.config import load_json, settings

log = logging.getLogger("pdm.auth")
COOKIE = "pdm_session"


def positions() -> list[dict]:
    return load_json("admins.json", {"positions": []})["positions"]


def mask_email(e: str) -> str:
    user, _, dom = e.partition("@")
    return (user[:2] + "•" * max(1, len(user) - 3) + user[-1:]) + "@" + dom if user else e


class AuthManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.pending: dict[str, dict] = {}  # position id -> otp record
        self.sent_log: dict[str, list[float]] = {}
        self.sessions: dict[str, dict] = {}

    def _position(self, pid: str) -> dict:
        p = next((p for p in positions() if p["id"] == pid), None)
        if p is None:
            raise HTTPException(404, "Unknown position")
        if not p.get("email"):
            raise HTTPException(403, f"No email registered for {p['title']}. Ask the plant admin to add one "
                                     "in config/admins.json.")
        return p

    @staticmethod
    def _hash(code: str, salt: str) -> str:
        return hashlib.sha256((salt + code).encode()).hexdigest()

    def request_otp(self, pid: str, ip: str) -> dict:
        from pdm.api import mailer  # local import keeps auth importable without SMTP config

        p = self._position(pid)
        now = time.time()
        with self.lock:
            sent = [t for t in self.sent_log.get(pid, []) if now - t < 900]
            if sent and now - sent[-1] < 30:
                raise HTTPException(429, f"Please wait {30 - int(now - sent[-1])} s before requesting another code.")
            if len(sent) >= 5:
                raise HTTPException(429, "Too many codes requested. Try again in 15 minutes.")
            code = f"{secrets.randbelow(10**6):06d}"
            salt = secrets.token_hex(8)
            self.pending[pid] = {"hash": self._hash(code, salt), "salt": salt, "attempts": 0,
                                 "expires": now + settings.otp_minutes * 60}
            self.sent_log[pid] = [*sent, now]
        channel = None
        fail_reason = None
        if settings.email_configured:
            subject, text, html_body = mailer.otp_email(p["title"], code, settings.otp_minutes, ip)
            try:
                mailer.send(p["email"], subject, text, html_body)
                channel = "email"
            except Exception as e:  # noqa: BLE001
                log.error("OTP email failed: %s", e)
                if isinstance(e, smtplib.SMTPAuthenticationError):
                    reason = "Gmail rejected the sender's App Password (check SMTP_PASSWORD)."
                elif isinstance(e, smtplib.SMTPServerDisconnected | OSError):
                    reason = ("The mail server could not be reached (SMTP ports blocked here). Use the Gmail "
                              "relay or Brevo over HTTPS - see README.")
                elif isinstance(e, mailer.EmailSendError):
                    reason = str(e)
                else:
                    reason = f"Sending failed ({type(e).__name__})."
                if not settings.dev_otp:
                    with self.lock:
                        self.pending.pop(pid, None)
                    raise HTTPException(502, f"Could not send the code. {reason}") from e
                fail_reason = reason
                log.warning("Email failed (%s); falling back to the server log because PDM_DEV_OTP=true", reason)
        if channel:
            pass
        elif settings.dev_otp:
            log.warning("PDM_DEV_OTP: sign-in code for %s is %s (%s)", p["title"], code,
                        "email failed" if fail_reason else "email not configured")
            print(f"\n*** DEV OTP for {p['title']}: {code} ***\n", flush=True)
            channel = "server-log"
        else:
            with self.lock:
                self.pending.pop(pid, None)
            raise HTTPException(503, "Email service is not configured on the server (SMTP_USER / SMTP_PASSWORD "
                                     "in .env).")
        return {"sent_to": mask_email(p["email"]), "channel": channel, "expires_in_s": int(settings.otp_minutes * 60),
                "email_error": fail_reason}

    def _session(self, pid: str, p: dict) -> tuple[str, dict]:
        token = secrets.token_urlsafe(32)
        user = {"role": "admin", "position_id": pid, "name": p["title"], "email": mask_email(p.get("email", "")),
                "expires": time.time() + settings.session_hours * 3600}
        self.sessions[token] = user
        return token, user

    def direct(self, pid: str) -> tuple[str, dict]:
        """Sign in without a code. Only allowed while ADMIN_OTP is off."""
        if settings.admin_otp:
            raise HTTPException(403, "This server requires an emailed sign-in code.")
        p = next((p for p in positions() if p["id"] == pid), None)
        if p is None:
            raise HTTPException(404, "Unknown position")
        with self.lock:
            return self._session(pid, p)

    def verify(self, pid: str, code: str) -> tuple[str, dict]:
        p = self._position(pid)
        with self.lock:
            rec = self.pending.get(pid)
            if rec is None or time.time() > rec["expires"]:
                self.pending.pop(pid, None)
                raise HTTPException(401, "Code expired or not requested. Request a new code.")
            rec["attempts"] += 1
            if rec["attempts"] > 5:
                self.pending.pop(pid, None)
                raise HTTPException(429, "Too many wrong attempts. Request a new code.")
            if not hmac.compare_digest(rec["hash"], self._hash(code.strip(), rec["salt"])):
                left = 5 - rec["attempts"]
                raise HTTPException(401, f"Wrong code. {left} attempt(s) left.")
            self.pending.pop(pid, None)
            return self._session(pid, p)

    def user(self, request: Request) -> dict:
        token = request.cookies.get(COOKIE)
        if token:
            u = self.sessions.get(token)
            if u and u["expires"] > time.time():
                return u
            self.sessions.pop(token, None)
        tech = request.cookies.get("pdm_tech", "")
        return {"role": "technician", "name": "Technician", "technician_id": tech or None}

    def logout(self, request: Request) -> None:
        self.sessions.pop(request.cookies.get(COOKIE, ""), None)


AUTH = AuthManager()


def current_user(request: Request) -> dict:
    return AUTH.user(request)


def require_admin(request: Request) -> dict:
    u = AUTH.user(request)
    if u["role"] != "admin":
        raise HTTPException(403, "Admin sign-in required.")
    return u
