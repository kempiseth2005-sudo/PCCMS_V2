"""E-mail sending. Every message is written to the `outbox` table; if SMTP is configured it is also sent.

Configure with environment variables (nothing is sent when PCCMS_SMTP_HOST is empty, the message stays in the outbox as 'saved'):
  PCCMS_SMTP_HOST, PCCMS_SMTP_PORT (587), PCCMS_SMTP_USER, PCCMS_SMTP_PASSWORD, PCCMS_SMTP_FROM, PCCMS_SMTP_SECURITY (starttls | ssl | none)
A mail failure never breaks the page: it is logged and the outbox row is marked 'failed' with the error."""

import logging
import os
import smtplib
import sqlite3
import threading
from email.message import EmailMessage

from flask import current_app

from .core import get_db, now

log = logging.getLogger("pccms.mail")


def smtp_config():
    host = os.environ.get("PCCMS_SMTP_HOST", "").strip()
    if not host:
        return None
    return dict(
        host=host,
        port=int(os.environ.get("PCCMS_SMTP_PORT", "587") or 587),
        user=os.environ.get("PCCMS_SMTP_USER", ""),
        password=os.environ.get("PCCMS_SMTP_PASSWORD", ""),
        sender=os.environ.get("PCCMS_SMTP_FROM") or os.environ.get("PCCMS_SMTP_USER") or "pccms@localhost",
        security=os.environ.get("PCCMS_SMTP_SECURITY", "starttls").lower(),
    )


def _deliver(cfg, to, subject, body):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = cfg["sender"], to, subject
    msg.set_content(body)
    cls = smtplib.SMTP_SSL if cfg["security"] == "ssl" else smtplib.SMTP
    with cls(cfg["host"], cfg["port"], timeout=15) as s:
        if cfg["security"] == "starttls":
            s.starttls()
        if cfg["user"]:
            s.login(cfg["user"], cfg["password"])
        s.send_message(msg)


def _send_and_mark(db_path, cfg, row_id, to, subject, body):
    status, err = "sent", None
    try:
        _deliver(cfg, to, subject, body)
    except Exception as e:  # noqa: BLE001 - any SMTP/network problem is recorded, never raised
        status, err = "failed", str(e)[:300]
        log.warning("e-mail to %s failed: %s", to, err)
    con = sqlite3.connect(db_path, timeout=10)
    try:
        con.execute(
            "UPDATE outbox SET status=?, error=?, sent_at=? WHERE id=?",
            (status, err, now() if status == "sent" else None, row_id),
        )
        con.commit()
    finally:
        con.close()


def queue_mail(to, subject, body):
    """Save the message in the outbox (inside the caller's transaction). Call send_pending() after db.commit()."""
    cfg = smtp_config()
    cur = get_db().execute(
        "INSERT INTO outbox(to_email,subject,body,created_at,status) VALUES (?,?,?,?,?)",
        (to, subject, body, now(), "queued" if cfg else "saved"),
    )
    return cur.lastrowid if cfg else None


def send_pending(row_id, to, subject, body):
    """After commit: send in the background so a slow mail server never blocks the page."""
    cfg = smtp_config()
    if not cfg or row_id is None:
        return
    threading.Thread(
        target=_send_and_mark, args=(current_app.config["DATABASE"], cfg, row_id, to, subject, body), daemon=True
    ).start()


def mail(to, subject, body):
    """queue + commit + send, for places that have no other transaction to wait for."""
    rid = queue_mail(to, subject, body)
    get_db().commit()
    send_pending(rid, to, subject, body)
