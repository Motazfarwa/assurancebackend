"""Double authentication of the login: the first connection from a browser asks, after the password, a 6-digit code sent
to the email saved on the user's account. The browser is then trusted: it stays signed in (a device token kept in the
browser opens a new session) and is never asked the code again, until the administrator resets the user's browsers.

App tables (not in the old software, untouched by the .BAK syncs), created when first needed:
- dbo.app_login_code: the codes sent (only their hash), valid 10 minutes, 5 tries;
- dbo.app_trusted_device: the trusted browsers (only the hash of their token).
The user's email is the app column "email" of the user table (kept by the .BAK syncs, as "archive").
"""
import datetime as dt
import hashlib
import hmac
import re
import secrets
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings

CODE_LIFETIME = dt.timedelta(minutes=10)
CODE_TRIES = 5
RESEND_AFTER = dt.timedelta(seconds=60)
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_ready = False


def _schema() -> str:
    return settings.db_schema


def ensure_tables(db: Session) -> None:
    global _ready
    if _ready:
        return
    s, users = _schema(), settings.db_user_table
    try:
        db.execute(text(f'ALTER TABLE "{s}"."{users}" ADD COLUMN IF NOT EXISTS "email" varchar(254)'))
        db.execute(text(f'''CREATE TABLE IF NOT EXISTS "{s}".app_login_code (
            challenge varchar(64) PRIMARY KEY, username varchar(100) NOT NULL, code_hash varchar(64) NOT NULL,
            email varchar(254) NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL,
            attempts integer NOT NULL DEFAULT 0, used boolean NOT NULL DEFAULT false)'''))
        db.execute(text(f'''CREATE TABLE IF NOT EXISTS "{s}".app_trusted_device (
            token_hash varchar(64) PRIMARY KEY, username varchar(100) NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
            last_used timestamptz, user_agent varchar(300), revoked boolean NOT NULL DEFAULT false)'''))
        db.execute(text(f'CREATE INDEX IF NOT EXISTS app_trusted_device_user ON "{s}".app_trusted_device (lower(username))'))
        db.commit()
        _ready = True
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Impossible de préparer la double authentification.") from exc


def _hash(value: str) -> str:
    return hmac.new(settings.auth_secret_key.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def mask_email(email: str) -> str:
    """f***z@gmail.com: enough to recognise the address, not to read it."""
    name, _, domain = email.partition("@")
    shown = name[0] + "***" + (name[-1] if len(name) > 2 else "")
    return f"{shown}@{domain}"


def valid_email(email: str | None) -> bool:
    return bool(email and EMAIL_PATTERN.match(email.strip()))


# ---- trusted browsers -------------------------------------------------------------------------------------------------

def trusted_user(db: Session, device_token: str | None) -> str | None:
    """The user a browser's device token was trusted for (None: unknown or reset), its use noted."""
    if not device_token or len(device_token) > 200:
        return None
    ensure_tables(db)
    row = db.execute(text(f'UPDATE "{_schema()}".app_trusted_device SET last_used = now() WHERE token_hash = :h AND NOT revoked RETURNING username'),
                     {"h": _hash(device_token)}).first()
    db.commit()
    return str(row[0]) if row else None


def trust_device(db: Session, username: str, user_agent: str | None) -> str:
    token = secrets.token_urlsafe(32)
    db.execute(text(f'INSERT INTO "{_schema()}".app_trusted_device (token_hash, username, last_used, user_agent) VALUES (:h, :u, now(), :a)'),
               {"h": _hash(token), "u": username, "a": (user_agent or "")[:300] or None})
    db.commit()
    return token


def reset_devices(db: Session, username: str) -> int:
    """Every browser of the user must give the code again at its next connection."""
    ensure_tables(db)
    count = db.execute(text(f'UPDATE "{_schema()}".app_trusted_device SET revoked = true WHERE lower(username) = lower(:u) AND NOT revoked'),
                       {"u": username}).rowcount
    db.commit()
    return count


def device_count(db: Session) -> dict[str, int]:
    ensure_tables(db)
    rows = db.execute(text(f'SELECT lower(username), count(*) FROM "{_schema()}".app_trusted_device WHERE NOT revoked GROUP BY 1')).all()
    return {str(name): int(count) for name, count in rows}


# ---- codes ------------------------------------------------------------------------------------------------------------

def _send_code(email: str, username: str, code: str) -> None:
    from app.routers.journal_employe import _email_configured, _send_email  # the app's email sending (Brevo or SMTP)

    if not _email_configured():
        raise HTTPException(status_code=503, detail="L’envoi d’emails n’est pas configuré sur le serveur : le code ne peut pas être envoyé.")
    subject = f"Code de connexion : {code}"
    body = (f"Bonjour {username},\n\nVotre code de vérification pour vous connecter à Gestion Assurances : {code}\n\n"
            "Il est valable 10 minutes. Si vous n’avez pas demandé à vous connecter, ignorez cet email et prévenez l’administrateur.")
    body_html = (f'<div style="font-family:Arial,sans-serif;color:#233c4b;font-size:14px"><p>Bonjour {username},</p>'
                 '<p>Votre code de vérification pour vous connecter à Gestion Assurances :</p>'
                 f'<p style="font-size:28px;font-weight:700;letter-spacing:6px;color:#1b7369;margin:12px 0">{code}</p>'
                 '<p style="color:#587079">Il est valable 10 minutes. Si vous n’avez pas demandé à vous connecter, ignorez cet email '
                 'et prévenez l’administrateur.</p></div>')
    try:
        _send_email(email, subject, body, body_html)
    except Exception as exc:  # noqa: BLE001 - any sending failure is told the same way
        raise HTTPException(status_code=503, detail="Le code n’a pas pu être envoyé par email. Réessayez dans un instant.") from exc


def start_challenge(db: Session, username: str, email: str) -> dict[str, Any]:
    """Sends a new code to the user's email; the earlier codes of the user stop working."""
    ensure_tables(db)
    s = _schema()
    recent = db.execute(text(f'SELECT created_at FROM "{s}".app_login_code WHERE lower(username) = lower(:u) AND NOT used '
                             'AND expires_at > now() ORDER BY created_at DESC LIMIT 1'), {"u": username}).scalar()
    if recent is not None and (wait := recent + RESEND_AFTER - _now()).total_seconds() > 0:
        raise HTTPException(status_code=429, detail=f"Un code vient d’être envoyé à {mask_email(email)} : patientez {int(wait.total_seconds()) + 1} s "
                                                    "avant d’en demander un nouveau.")
    code = f"{secrets.randbelow(1_000_000):06d}"
    challenge = secrets.token_urlsafe(24)
    db.execute(text(f'UPDATE "{s}".app_login_code SET used = true WHERE lower(username) = lower(:u) AND NOT used'), {"u": username})
    db.execute(text(f'DELETE FROM "{s}".app_login_code WHERE expires_at < now() - interval \'1 day\''))
    db.execute(text(f'INSERT INTO "{s}".app_login_code (challenge, username, code_hash, email, expires_at) VALUES (:c, :u, :h, :e, :x)'),
               {"c": challenge, "u": username, "h": _hash(f"{challenge}:{code}"), "e": email, "x": _now() + CODE_LIFETIME})
    _send_code(email, username, code)
    db.commit()
    return {"otp_required": True, "challenge": challenge, "email": mask_email(email), "expires_in": int(CODE_LIFETIME.total_seconds())}


def _challenge_row(db: Session, challenge: str) -> Any:
    ensure_tables(db)
    row = db.execute(text(f'SELECT * FROM "{_schema()}".app_login_code WHERE challenge = :c'), {"c": challenge}).mappings().first()
    if row is None or row["used"]:
        raise HTTPException(status_code=401, detail="Ce code n’est plus valable : reconnectez-vous pour en recevoir un nouveau.")
    if row["expires_at"] < _now():
        raise HTTPException(status_code=401, detail="Le code a expiré : reconnectez-vous pour en recevoir un nouveau.")
    if row["attempts"] >= CODE_TRIES:
        raise HTTPException(status_code=429, detail="Trop d’essais : reconnectez-vous pour recevoir un nouveau code.")
    return row


def check_code(db: Session, challenge: str, code: str) -> str:
    """The user whose code this is (the code then used); a wrong code counts as a try."""
    row = _challenge_row(db, challenge)
    s = _schema()
    if not hmac.compare_digest(row["code_hash"], _hash(f"{challenge}:{code.strip()}")):
        db.execute(text(f'UPDATE "{s}".app_login_code SET attempts = attempts + 1 WHERE challenge = :c'), {"c": challenge})
        db.commit()
        left = CODE_TRIES - row["attempts"] - 1
        raise HTTPException(status_code=401, detail=f"Code incorrect. {left} essai(s) restant(s)." if left > 0 else "Code incorrect. Trop d’essais : reconnectez-vous pour recevoir un nouveau code.")
    db.execute(text(f'UPDATE "{s}".app_login_code SET used = true WHERE challenge = :c'), {"c": challenge})
    db.commit()
    return str(row["username"])


def resend_code(db: Session, challenge: str) -> dict[str, Any]:
    row = _challenge_row(db, challenge)
    return start_challenge(db, str(row["username"]), str(row["email"]))
