"""Email delivery for OTP codes and critical alerts. Three transports, first configured wins:

1. Gmail relay (GMAIL_RELAY_URL + GMAIL_RELAY_SECRET): a tiny Google Apps Script web app
   (scripts/gmail_relay.gs) that sends from your own Gmail over HTTPS. Free, ~100 mails/day,
   mail genuinely comes from the Gmail account, and it works where SMTP ports are blocked.
2. Brevo API (BREVO_API_KEY + MAIL_FROM): transactional email service over HTTPS, 300 mails/day free.
3. Gmail SMTP (SMTP_USER + SMTP_PASSWORD App Password), ports 465 then 587. Blocked on Render's
   free plan and on many campus networks.

Every message is multipart (plain text + HTML) so it renders in any client and is
less likely to be marked as spam.
"""

from __future__ import annotations

import html
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

import httpx

from pdm.config import settings

BRAND = "#1fb6c9"


class EmailNotConfigured(RuntimeError):
    pass


class EmailSendError(RuntimeError):
    pass


def send(to: str, subject: str, text: str, html_body: str) -> None:
    transport = settings.mail_transport
    if transport is None:
        raise EmailNotConfigured("No email transport configured in .env")
    if transport == "gmail-relay":
        return _send_gmail_relay(to, subject, text, html_body)
    if transport == "brevo":
        return _send_brevo(to, subject, text, html_body)
    return _send_smtp(to, subject, text, html_body)


def _send_gmail_relay(to, subject, text, html_body):
    r = httpx.post(settings.gmail_relay_url, follow_redirects=True, timeout=30, json={
        "secret": settings.gmail_relay_secret, "to": to, "subject": subject, "text": text, "html": html_body,
        "name": settings.mail_from_name})
    try:
        ok = r.status_code == 200 and r.json().get("ok")
    except ValueError:
        ok = False
    if not ok:
        raise EmailSendError(f"Gmail relay failed (HTTP {r.status_code}): {r.text[:150]}")


def _send_brevo(to, subject, text, html_body):
    r = httpx.post("https://api.brevo.com/v3/smtp/email", timeout=30,
                   headers={"api-key": settings.brevo_api_key, "accept": "application/json"},
                   json={"sender": {"name": settings.mail_from_name, "email": settings.mail_from},
                         "to": [{"email": to}], "subject": subject, "textContent": text, "htmlContent": html_body})
    if r.status_code >= 300:
        raise EmailSendError(f"Brevo failed (HTTP {r.status_code}): {r.text[:150]}")


def _send_smtp(to, subject, text, html_body):
    msg = EmailMessage()
    msg["From"] = formataddr((settings.mail_from_name, settings.smtp_user))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain="fore-sense.local")
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    ctx = ssl.create_default_context()
    last: Exception | None = None
    # Try the configured port first, then the other Gmail port (some networks block one of them)
    for port in dict.fromkeys([settings.smtp_port, 465, 587]):
        try:
            if port == 465:
                with smtplib.SMTP_SSL(settings.smtp_host, port, context=ctx, timeout=20) as s:
                    s.login(settings.smtp_user, settings.smtp_password)
                    s.send_message(msg)
            else:
                with smtplib.SMTP(settings.smtp_host, port, timeout=20) as s:
                    s.starttls(context=ctx)
                    s.login(settings.smtp_user, settings.smtp_password)
                    s.send_message(msg)
            return
        except smtplib.SMTPAuthenticationError:
            raise  # wrong user / app password: another port will not help
        except (smtplib.SMTPServerDisconnected, OSError) as e:
            last = e
    raise smtplib.SMTPServerDisconnected(
        f"Mail server closed the connection on every port ({type(last).__name__}). The network may be blocking "
        "email sign-in; try another network (e.g. a phone hotspot)."
    )


def _frame(title: str, body_html: str, footer: str) -> str:
    return f"""<!DOCTYPE html><html><body style="margin:0;background:#0f1214;font-family:Segoe UI,Roboto,Arial,sans-serif">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#0f1214;padding:24px 0"><tr><td align="center">
<table width="560" cellpadding="0" cellspacing="0" style="background:#171b1f;border:1px solid #2a3136;border-radius:10px;overflow:hidden">
<tr><td style="padding:18px 28px;border-bottom:1px solid #2a3136">
<span style="display:inline-block;width:12px;height:12px;background:{BRAND};border-radius:3px;margin-right:8px"></span>
<span style="color:#e8eef2;font-size:15px;font-weight:600">Fore-Sense</span>
<span style="color:#8b979f;font-size:13px"> · Fab predictive maintenance</span></td></tr>
<tr><td style="padding:28px">
<h1 style="margin:0 0 14px;color:#e8eef2;font-size:20px">{html.escape(title)}</h1>{body_html}</td></tr>
<tr><td style="padding:16px 28px;border-top:1px solid #2a3136;color:#6f7c84;font-size:12px">{footer}</td></tr>
</table></td></tr></table></body></html>"""


def otp_email(position: str, code: str, minutes: float, ip: str) -> tuple[str, str, str]:
    now = datetime.now().strftime("%d %b %Y, %H:%M")
    subject = f"{code} is your Plant Manager sign-in code · Fore-Sense"
    text = (f"Plant Manager sign-in code for {position}: {code}\n\n"
            f"The code expires in {minutes:.0f} minutes and can be used once.\n"
            f"Requested {now} from {ip}.\n\n"
            "If you did not try to sign in, ignore this email; nobody can sign in without the code.")
    body = f"""<p style="color:#c5cfd5;font-size:14px;line-height:1.6;margin:0 0 18px">
Use this code to sign in to the Plant Manager dashboard as <b style="color:#e8eef2">{html.escape(position)}</b>.</p>
<div style="background:#0f1214;border:1px solid #2a3136;border-radius:8px;padding:18px;text-align:center;margin:0 0 18px">
<span style="font-family:Consolas,Menlo,monospace;font-size:34px;letter-spacing:10px;color:{BRAND};font-weight:700">{code}</span></div>
<p style="color:#8b979f;font-size:13px;line-height:1.6;margin:0">Expires in <b>{minutes:.0f} minutes</b> and works once.
Requested {now} from {html.escape(ip)}.</p>"""
    footer = ("If you did not try to sign in, you can ignore this email: nobody can sign in without the code. "
              "Never share this code.")
    return subject, text, _frame("Your Plant Manager sign-in code", body, footer)


def alert_email(alert: dict, machine: dict | None) -> tuple[str, str, str]:
    sev = alert["severity"].upper()
    mid = alert.get("machine_id") or "Fleet"
    subject = f"[{sev}] {mid}: {alert['title']}"
    lines = [f"{alert['title']} ({sev})", f"Machine: {mid}", alert["message"], "", f"Action: {alert['action']}"]
    rows = ""
    if machine:
        rows = (f"<tr><td style='color:#8b979f;padding:4px 0'>24 h failure risk</td><td style='color:#e8eef2'>"
                f"{machine['risk']:.0%}</td></tr><tr><td style='color:#8b979f;padding:4px 0'>Likely part</td>"
                f"<td style='color:#e8eef2'>{html.escape(machine['component']['label'])}</td></tr>")
        lines += [f"Risk: {machine['risk']:.0%}", f"Likely part: {machine['component']['label']}"]
    color = "#f04438" if alert["severity"] == "critical" else "#f5a623"
    body = f"""<p style="margin:0 0 14px"><span style="background:{color};color:#111;font-weight:700;font-size:12px;
padding:3px 8px;border-radius:4px">{sev}</span> <span style="color:#e8eef2;font-weight:600">{html.escape(mid)}</span></p>
<p style="color:#c5cfd5;font-size:14px;line-height:1.6">{html.escape(alert['message'])}</p>
<table style="font-size:13px;margin:8px 0 14px">{rows}</table>
<div style="background:#0f1214;border-left:3px solid {color};padding:12px 14px;color:#e8eef2;font-size:13px">
<b>Recommended action:</b> {html.escape(alert['action'])}</div>"""
    return subject, "\n".join(lines), _frame(alert["title"], body, "Automatic alert from Fore-Sense.")
