"""Messages types of the agency, kept in one place (module « Messages types », one tab per message).

Each message sent to the clients by WhatsApp or by email is written once here and offered in its sending window (it can
still be changed there before sending): the mémoire de règlement, the déclaration de sinistre, the quittance and the
list of the polices. Their placeholders ({client}, {date}…) are replaced by the app when the window opens.
Kept in dbo."TMessageType" (created when first saved); until then the app's default message is used.
"""
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import require_current_user
from app.database import get_db

router = APIRouter(prefix="/api/messages", tags=["Messages"], dependencies=[Depends(require_current_user)])

KINDS = {"memoire": "Mémoire de règlement", "sinistre": "Déclaration de sinistre", "quittance": "Quittance", "polices": "Liste des polices"}
# the same messages in Italian, sent to the clients of Italian nationality (key followed by « _it »)
KINDS.update({f"{cle}_it": f"{titre} (italien)" for cle, titre in list(KINDS.items())})
DDL = """
    CREATE TABLE IF NOT EXISTS dbo."TMessageType" (
        cle character varying(30) PRIMARY KEY,
        sujet character varying(200),
        message character varying(4000) NOT NULL,
        modifie_par character varying(50),
        modifie_le timestamp NOT NULL DEFAULT now()
    )
"""


class MessageUpdate(BaseModel):
    sujet: str | None = Field(default=None, max_length=200)
    message: str = Field(min_length=1, max_length=4000)


def _kind(cle: str) -> str:
    if cle not in KINDS:
        raise HTTPException(status_code=404, detail="Message inconnu.")
    return cle


@router.get("/{cle}")
def get_message(cle: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """The message saved (null fields: none saved yet, the app's default applies)."""
    _kind(cle)
    try:
        exists = db.execute(text("SELECT to_regclass('dbo.\"TMessageType\"')")).scalar()
        row = db.execute(text('SELECT sujet, message, modifie_par, modifie_le FROM dbo."TMessageType" WHERE cle = :k'), {"k": cle}).mappings().first() if exists else None
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Base de données indisponible.") from exc
    return {"cle": cle, "titre": KINDS[cle], "sujet": row["sujet"] if row else None, "message": row["message"] if row else None,
            "modifie_par": row["modifie_par"] if row else None, "modifie_le": row["modifie_le"].isoformat() if row and row["modifie_le"] else None}


@router.put("/{cle}")
def save_message(cle: str, payload: MessageUpdate, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    _kind(cle)
    try:
        db.execute(text(DDL))
        db.execute(text("""
            INSERT INTO dbo."TMessageType" (cle, sujet, message, modifie_par, modifie_le) VALUES (:k, :s, :m, :u, :t)
            ON CONFLICT (cle) DO UPDATE SET sujet = EXCLUDED.sujet, message = EXCLUDED.message, modifie_par = EXCLUDED.modifie_par, modifie_le = EXCLUDED.modifie_le
        """), {"k": cle, "s": (payload.sujet or "").strip() or None, "m": payload.message.strip(), "u": str(user.get("sub") or "")[:50], "t": datetime.now()})
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Impossible d'enregistrer le message.") from exc
    return get_message(cle, db)
