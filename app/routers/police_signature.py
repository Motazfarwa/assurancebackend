"""Signature of a police: signée or not. A police not signed yet gets a date de rappel; from that day on, the employee who
created it (and the administrator) sees it in the bell of the workspace until it is marked signée.

Kept apart in dbo."TPoliceSignature" (the legacy TPolice is not changed), created on first use.
"""
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import require_current_user
from app.database import get_db
from app.routers.access import is_admin

router = APIRouter(prefix="/api/polices-signature", tags=["Signature des polices"])

SIGNATURE_DDL = """
CREATE TABLE IF NOT EXISTS dbo."TPoliceSignature" (
    num_int varchar(15) PRIMARY KEY,
    signee boolean NOT NULL DEFAULT FALSE,
    date_rappel date,
    utilisateur varchar(60),
    date_saisie timestamptz DEFAULT now(),
    date_signature timestamptz
)
"""
_ready = False


def _ensure(db: Session) -> None:
    global _ready
    if not _ready:
        db.execute(text(SIGNATURE_DDL))
        db.commit()
        _ready = True


def _today() -> date:
    return datetime.now(ZoneInfo("Africa/Tunis")).date()


class SignatureIn(BaseModel):
    signee: bool
    date_rappel: date | None = None


def _plain(row: Any) -> dict[str, Any]:
    return {key: value.isoformat() if hasattr(value, "isoformat") else value for key, value in dict(row).items()}


@router.get("/rappels")
def reminders(user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """The polices not signed whose date de rappel has come: the user's own (every user's for the administrator)."""
    _ensure(db)
    admin = is_admin(user)
    rows = db.execute(text(f"""
        SELECT s.num_int, TRIM(p.num_police) AS num_police, TRIM(p.code_client) AS code_client, TRIM(c.nom_client) AS nom_client,
               TRIM(co.nom_compagnie) AS nom_compagnie, s.date_rappel, s.utilisateur
        FROM dbo."TPoliceSignature" s
        LEFT JOIN dbo."TPolice" p ON TRIM(p.num_int) = s.num_int
        LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(p.code_client)
        LEFT JOIN dbo."TCompagnie" co ON co.code_compagnie = p.code_compagnie
        WHERE NOT s.signee AND s.date_rappel IS NOT NULL AND s.date_rappel <= :today
          {"" if admin else "AND LOWER(TRIM(s.utilisateur)) = LOWER(TRIM(:me))"}
        ORDER BY s.date_rappel, s.num_int
    """), {"today": _today(), "me": str(user["sub"])}).mappings().all()
    return {"items": [_plain(row) for row in rows]}


@router.get("/{num_int}")
def get_signature(num_int: str, _: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    _ensure(db)
    row = db.execute(text('SELECT num_int, signee, date_rappel, utilisateur FROM dbo."TPoliceSignature" WHERE num_int = :n'),
                     {"n": num_int.strip()}).mappings().first()
    return _plain(row) if row else {"num_int": num_int.strip(), "signee": None, "date_rappel": None, "utilisateur": None}


@router.put("/{num_int}")
def set_signature(num_int: str, payload: SignatureIn, user: dict[str, Any] = Depends(require_current_user),
                  db: Session = Depends(get_db)) -> dict[str, Any]:
    """Signée, or not signée with its date de rappel (today or later). The employee who first records it is the one reminded."""
    _ensure(db)
    number = num_int.strip()
    if not payload.signee and payload.date_rappel is None:
        raise HTTPException(status_code=422, detail="Une police non signée a besoin d’une date de rappel.")
    if not payload.signee and payload.date_rappel < _today():
        raise HTTPException(status_code=422, detail="La date de rappel ne peut pas être passée.")
    try:
        if db.execute(text('SELECT 1 FROM dbo."TPolice" WHERE TRIM(num_int) = :n'), {"n": number}).first() is None:
            raise HTTPException(status_code=404, detail="Police introuvable.")
        db.execute(text("""
            INSERT INTO dbo."TPoliceSignature" (num_int, signee, date_rappel, utilisateur, date_signature)
            VALUES (:n, :s, :d, :u, CASE WHEN :s THEN now() END)
            ON CONFLICT (num_int) DO UPDATE SET signee = EXCLUDED.signee, date_rappel = EXCLUDED.date_rappel,
                date_signature = CASE WHEN EXCLUDED.signee THEN COALESCE(dbo."TPoliceSignature".date_signature, now()) END
        """), {"n": number, "s": payload.signee, "d": None if payload.signee else payload.date_rappel, "u": str(user["sub"])[:60]})
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail=f"Enregistrement impossible : {str(getattr(exc, 'orig', exc))[:200]}") from exc
    return {"num_int": number, "signee": payload.signee, "date_rappel": None if payload.signee else payload.date_rappel.isoformat()}
