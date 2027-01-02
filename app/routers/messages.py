"""Messages types of the agency, kept in one place (module « Messages types », one tab per message).

Each message sent to the clients by WhatsApp or by email is written once here and offered in its sending window (it can
still be changed there before sending): the mémoire de règlement, the déclaration de sinistre, the quittance and the
list of the polices. Their placeholders ({client}, {date}…) are replaced by the app when the window opens.
Kept in dbo."TMessageType" (created when first saved); until then the app's default message is used.

Each message also has an Italian version (key followed by « _it »), sent to the clients of Italian nationality. It is
kept in step with the French one: when the French message is saved, it is translated into Italian (Claude, else Gemini)
and saved as the Italian version. The Italian row keeps the French text it matches (column source): an Italian message
read while the French one has changed since is translated again first. An Italian message corrected by hand stays as
typed until the French message is changed.
"""
import json
import logging
import re
from datetime import datetime
from typing import Any

import anthropic
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import require_current_user
from app.config import settings
from app.database import get_db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/messages", tags=["Messages"], dependencies=[Depends(require_current_user)])

KINDS = {"memoire": "Mémoire de règlement", "sinistre": "Déclaration de sinistre", "quittance": "Quittance", "polices": "Liste des polices", "flotte": "Polices flotte"}
# the same messages in Italian, sent to the clients of Italian nationality (key followed by « _it »)
KINDS.update({f"{cle}_it": f"{titre} (italien)" for cle, titre in list(KINDS.items())})
AUTO = "traduction automatique"  # modifie_par of an Italian message translated by the app
DDL = """
    CREATE TABLE IF NOT EXISTS dbo."TMessageType" (
        cle character varying(30) PRIMARY KEY,
        sujet character varying(200),
        message character varying(4000) NOT NULL,
        modifie_par character varying(50),
        modifie_le timestamp NOT NULL DEFAULT now()
    )
"""
# the French text an Italian message matches (its subject and message)
SOURCE_DDL = 'ALTER TABLE dbo."TMessageType" ADD COLUMN IF NOT EXISTS source text'
_source_ready = False  # the column source added (once per process)
CODE_RE = re.compile(r"\{\s*([a-z_]+)\s*\}", re.IGNORECASE)


class MessageUpdate(BaseModel):
    sujet: str | None = Field(default=None, max_length=200)
    message: str = Field(min_length=1, max_length=4000)


def _kind(cle: str) -> str:
    if cle not in KINDS:
        raise HTTPException(status_code=404, detail="Message inconnu.")
    return cle


def _ensure_source(db: Session) -> None:
    global _source_ready  # noqa: PLW0603
    if not _source_ready:
        db.execute(text(SOURCE_DDL))
        db.commit()
        _source_ready = True


def _row(db: Session, cle: str) -> dict[str, Any] | None:
    if not db.execute(text("SELECT to_regclass('dbo.\"TMessageType\"')")).scalar():
        return None
    _ensure_source(db)
    row = db.execute(text('SELECT sujet, message, modifie_par, modifie_le, source FROM dbo."TMessageType" WHERE cle = :k'), {"k": cle}).mappings().first()
    return dict(row) if row else None


def _source(french: dict[str, Any] | None) -> str:
    """The French text an Italian message is made from: its subject and message ('' when none is saved)."""
    return f"{french.get('sujet') or ''}\n---\n{french['message']}" if french else ""


def _upsert(db: Session, cle: str, sujet: str | None, message: str, user: str, source: str | None) -> None:
    db.execute(text(DDL))
    _ensure_source(db)
    db.execute(text("""
        INSERT INTO dbo."TMessageType" (cle, sujet, message, modifie_par, modifie_le, source) VALUES (:k, :s, :m, :u, :t, :src)
        ON CONFLICT (cle) DO UPDATE SET sujet = EXCLUDED.sujet, message = EXCLUDED.message, modifie_par = EXCLUDED.modifie_par,
            modifie_le = EXCLUDED.modifie_le, source = EXCLUDED.source
    """), {"k": cle, "s": (sujet or "").strip() or None, "m": message.strip(), "u": user[:50], "t": datetime.now(), "src": source})


def _codes(value: str) -> list[str]:
    return sorted(code.lower() for code in CODE_RE.findall(value or ""))


TRANSLATE_PROMPT = (
    "Translate this message of an insurance agency in Tunisia to its client from French into Italian, in a polite and "
    "natural Italian (« Gentile … », « Cordiali saluti »). Keep EXACTLY, unchanged and untranslated: every code written in "
    "braces such as {client}, {DATE} or {total} (same spelling, same case), the line breaks and blank lines, the names of "
    "people and companies (Cabinet d'Assurances Jemmali…), the phone numbers, the email addresses, the amounts and the "
    "abbreviations TND / DT. Translate the words around them only. Return the subject and the message."
)


def _translate(sujet: str, message: str) -> tuple[str, str]:
    """The subject and the message in Italian (Claude, else Gemini). Raises when no service answers or when a code in
    braces is lost or changed (the message would no longer be filled at sending)."""
    source = json.dumps({"subject": sujet, "message": message}, ensure_ascii=False)
    if settings.anthropic_api_key:
        client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
        schema = {"type": "object", "properties": {"subject": {"type": "string"}, "message": {"type": "string"}},
                  "required": ["subject", "message"], "additionalProperties": False}
        response = client.messages.create(
            model=settings.assistant_model, max_tokens=4000,
            output_config={"format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": f"{TRANSLATE_PROMPT}\n\n{source}"}],
        )
        data = json.loads(next((block.text for block in response.content if block.type == "text"), "{}"))
    elif settings.gemini_api_key:
        from app.routers.assistant import _gemini_generate  # noqa: PLC0415 (only when needed)
        schema = {"type": "OBJECT", "properties": {"subject": {"type": "STRING"}, "message": {"type": "STRING"}}, "required": ["subject", "message"]}
        answer = _gemini_generate({
            "contents": [{"parts": [{"text": f"{TRANSLATE_PROMPT}\n\n{source}"}]}],
            "generationConfig": {"response_mime_type": "application/json", "response_schema": schema, "temperature": 0},
        })
        parts = (answer.get("candidates") or [{}])[0].get("content", {}).get("parts") or []
        data = json.loads("".join(part.get("text", "") for part in parts))
    else:
        raise RuntimeError("aucun service de traduction configuré sur le serveur")
    sujet_it, message_it = str(data.get("subject") or "").strip(), str(data.get("message") or "").strip()
    if not message_it:
        raise RuntimeError("traduction vide")
    if _codes(message_it) != _codes(message) or _codes(sujet_it) != _codes(sujet):
        raise RuntimeError("les codes entre accolades ont été modifiés par la traduction")
    return sujet_it[:200], message_it[:4000]


def _sync_italian(db: Session, cle: str, force: bool = False) -> str | None:
    """Translates the French message of cle into its Italian version when the Italian one does not match it (or when
    force). Returns a warning when it could not be done (the Italian message then stays as it was)."""
    french = _row(db, cle)
    if not french:
        return None  # no French message saved: the Italian default of the app applies
    italian = _row(db, f"{cle}_it")
    source = _source(french)
    if italian and italian.get("source") == source and not force:
        return None
    try:
        sujet_it, message_it = _translate(french.get("sujet") or "", french["message"])
    except Exception as exc:  # noqa: BLE001 (any failure of the service: the Italian message stays as it was)
        logger.warning("Traduction du message %s impossible : %s", cle, exc)
        return f"Traduction automatique en italien impossible ({exc}) : le message en italien n’a pas été mis à jour."
    _upsert(db, f"{cle}_it", sujet_it, message_it, AUTO, source)
    db.commit()
    return None


def _out(cle: str, row: dict[str, Any] | None, avertissement: str | None = None) -> dict[str, Any]:
    out = {"cle": cle, "titre": KINDS[cle], "sujet": row["sujet"] if row else None, "message": row["message"] if row else None,
           "modifie_par": row["modifie_par"] if row else None, "modifie_le": row["modifie_le"].isoformat() if row and row["modifie_le"] else None}
    if cle.endswith("_it"):
        out["traduction_auto"] = bool(row and row["modifie_par"] == AUTO)
    if avertissement:
        out["avertissement"] = avertissement
    return out


@router.get("/{cle}")
def get_message(cle: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """The message saved (null fields: none saved yet, the app's default applies). An Italian message is first brought in
    step with the French one when that one has changed since."""
    _kind(cle)
    try:
        warning = _sync_italian(db, cle[:-3]) if cle.endswith("_it") else None
        return _out(cle, _row(db, cle), warning)
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Base de données indisponible.") from exc


@router.put("/{cle}")
def save_message(cle: str, payload: MessageUpdate, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Saves a message. The French one: its Italian version is translated from it at once. The Italian one (corrected by
    hand): kept as typed until the French message changes."""
    _kind(cle)
    italian = cle.endswith("_it")
    try:
        source = _source(_row(db, cle[:-3])) if italian else None
        _upsert(db, cle, payload.sujet, payload.message, str(user.get("sub") or ""), source)
        db.commit()
        warning = None if italian else _sync_italian(db, cle)
        out = _out(cle, _row(db, cle), warning)
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Impossible d'enregistrer le message.") from exc
    if not italian and not warning:
        out["traduit"] = True  # the Italian version follows this message
    return out


@router.post("/{cle}/traduire")
def translate_message(cle: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """« Retraduire depuis le français »: the Italian version made again from the French message saved."""
    _kind(cle)
    cle = cle.removesuffix("_it")
    try:
        if not _row(db, cle):
            raise HTTPException(status_code=409, detail="Enregistrez d’abord le message en français : la version italienne en est la traduction.")
        warning = _sync_italian(db, cle, force=True)
        if warning:
            raise HTTPException(status_code=502, detail=warning)
        return _out(f"{cle}_it", _row(db, f"{cle}_it"))
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Base de données indisponible.") from exc
