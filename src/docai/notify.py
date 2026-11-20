"""Change and failure notices: webhook (Slack/Mattermost/Discord-compatible) and/or e-mail; always logged."""
import logging
import smtplib
from email.message import EmailMessage

import httpx

from .config import settings
from .db import conn

log = logging.getLogger(__name__)


def send(kind: str, subject: str, body: str, source_id: str | None = None) -> dict:
    s = settings()
    channels, errors = [], []
    if s.notify_webhook:
        try:
            r = httpx.post(s.notify_webhook, json={"text": f"*{subject}*\n{body}", "content": f"**{subject}**\n{body}"},
                           timeout=15)
            r.raise_for_status()
            channels.append("webhook")
        except httpx.HTTPError as e:
            errors.append(f"webhook: {e}")
    if s.smtp_host and s.notify_email_to:
        try:
            msg = EmailMessage()
            msg["Subject"], msg["From"], msg["To"] = f"[docai] {subject}", s.smtp_from, s.notify_email_to
            msg.set_content(body)
            with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as m:
                if s.smtp_starttls:
                    m.starttls()
                if s.smtp_user:
                    m.login(s.smtp_user, s.smtp_password or "")
                m.send_message(msg)
            channels.append("email")
        except (OSError, smtplib.SMTPException) as e:
            errors.append(f"email: {e}")
    log.info("notice [%s] %s%s", kind, subject, f" (errors: {errors})" if errors else "")
    with conn() as c:
        c.execute("""INSERT INTO ops.notifications (kind, source_id, subject, body, channels, errors)
                     VALUES (%s,%s,%s,%s,%s,%s)""", (kind, source_id, subject, body, channels, "; ".join(errors) or None))
    return {"channels": channels, "errors": errors}


def after_ingest(entry: dict, result: dict) -> None:
    """Notify about new versions (with clause counts and drafts needing review) and about failures."""
    name = entry.get("title") or entry["id"]
    for ch in result.get("changes", []):
        with conn() as c:
            drafts = c.execute("""SELECT count(*) AS n FROM templates.generated_documents
                                  WHERE status='needs_review'""").fetchone()["n"]
        kind = {"official_amendment": "Official amendment", "silent_change": "SILENT change (no new official version)"
                }.get(ch.get("kind"), "Change")
        body = (f"{kind}, now v{ch.get('rev')}: {ch['changed']} changed, {ch['added']} added, {ch['removed']} removed, {ch.get('moved', 0)} moved clauses "
                f"[{ch['language']}].\nReview: `docai changes` or MCP get_diff({ch['id']}).")
        if ch.get("alerts"):
            body += f"\n{ch['alerts']} alert(s) on clauses that templates/drafts/other clauses depend on: `/alerts`."
        if drafts:
            body += f"\n{drafts} generated document(s) cite affected clauses and are marked needs_review."
        send("change", f"{name} changed", body, entry["id"])
    problems = result.get("failed", 0) + result.get("blocked", 0) + result.get("gone", 0)
    if problems or result.get("run_status") == "failed":
        send("failure", f"{name}: crawl problems",
             f"failed={result.get('failed', 0)} blocked={result.get('blocked', 0)} gone={result.get('gone', 0)}\n"
             + "\n".join(result.get("errors", [])) + "\nDetails: `docai crawl failed`.", entry["id"])
