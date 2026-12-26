"""Ordres de virement of a feuille de caisse (button of the module 560): the letters to the bank, made every half month for
each compagnie, one paying the solde to the compagnie and one paying the commission nette to the agency.

The amounts come from the feuille de caisse (routers/journaux.py). Here are only the bank details printed on the letters:
one row per compagnie (the account it is paid on, and the agency account debited), and the code 0 for the agency's own
account its commissions are paid on. Only the administrator changes them."""
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import require_current_user
from app.database import get_db
from app.routers.access import is_admin

router = APIRouter(prefix="/api/ordres-virement", tags=["Ordres de virement"], dependencies=[Depends(require_current_user)])

DDL = """CREATE TABLE IF NOT EXISTS dbo."TOrdreVirementCompte" (
    code_compagnie integer PRIMARY KEY,
    beneficiaire varchar(80) NOT NULL,
    banque varchar(60) NOT NULL,
    adresse varchar(120) NOT NULL,
    iban varchar(24) NOT NULL,
    banque_debit varchar(80),
    compte_debit varchar(20),
    update_user varchar(50),
    update_date timestamp NOT NULL DEFAULT now()
)"""
FIELDS = ("beneficiaire", "banque", "adresse", "iban", "banque_debit", "compte_debit")
# The details of the agency's own letters (GAT, 15/12/2026; MAGHREBIA: « RS COMM MAGHREBIA » and « Agence RS COMM
# MAGHREBIA », 15/12/2026), used until others are saved. Nothing is known for the other compagnies (BH: its letters
# known are the commission ones, paid to the agency): they are typed once.
KNOWN: dict[int, dict[str, str]] = {
    0: {"beneficiaire": "WALID JEMMALI AGENCE", "banque": "ATTIJARI BANK", "adresse": "Mutuelle Ville",
        "iban": "TN5904076161009519496588", "banque_debit": "", "compte_debit": ""},
    9: {"beneficiaire": "GAT ASSURANCES", "banque": "BIAT", "adresse": "TUNIS", "iban": "TN5908005000651000780671",
        "banque_debit": "ATTIJARI BANK Mutuelle Ville", "compte_debit": "04076161009424923237"},
    3: {"beneficiaire": "MAGHREBIA ASSURANCES", "banque": "ATTIJARI BANK", "adresse": "LE BELVEDERE", "iban": "TN5904105044404700652566",
        "banque_debit": "ATTIJARI BANK Mutuelle Ville", "compte_debit": "04076161009437837914"},
}


def rib_ok(digits: str) -> bool:
    """A Tunisian RIB: 20 digits, the last two being its key (97 - the first 18 followed by 00, modulo 97)."""
    return bool(re.fullmatch(r"[0-9]{20}", digits)) and 97 - int(digits[:18]) * 100 % 97 == int(digits[18:])


class Compte(BaseModel):
    beneficiaire: str = Field(min_length=1, max_length=80)
    banque: str = Field(min_length=1, max_length=60)
    adresse: str = Field(min_length=1, max_length=120)
    iban: str = Field(min_length=1, max_length=40)
    banque_debit: str = Field(default="", max_length=80)
    compte_debit: str = Field(default="", max_length=40)


def _fail(exc: SQLAlchemyError) -> HTTPException:
    return HTTPException(status_code=503, detail=f"Base de données indisponible : {str(getattr(exc, 'orig', exc))[:200]}")


@router.get("/comptes")
def accounts(user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """The bank details of each compagnie (0: the agency): those saved, else those known from the agency's letters."""
    try:
        db.execute(text(DDL))
        db.commit()
        rows = db.execute(text('SELECT * FROM dbo."TOrdreVirementCompte"')).mappings().all()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    saved = {row["code_compagnie"]: {key: row[key] or "" for key in FIELDS} for row in rows}
    return {"comptes": {str(code): values for code, values in {**KNOWN, **saved}.items()}, "modifiable": is_admin(user)}


@router.put("/comptes/{code}")
def save_account(code: int, payload: Compte, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    if not is_admin(user):
        raise HTTPException(status_code=403, detail="Seul l’administrateur peut modifier les coordonnées bancaires.")
    values = {key: " ".join(str(getattr(payload, key)).split()) for key in FIELDS}
    if not all(values[key] for key in ("beneficiaire", "banque", "adresse")):
        raise HTTPException(status_code=422, detail="Saisissez le bénéficiaire, sa banque et son adresse.")
    values["iban"] = re.sub(r"\s", "", values["iban"]).upper()
    if not values["iban"].startswith("TN59") or not rib_ok(values["iban"][4:]):
        raise HTTPException(status_code=422, detail="L’IBAN est incorrect : TN59 suivi des 20 chiffres du RIB (la clé ne correspond pas).")
    if code != 0:
        values["compte_debit"] = re.sub(r"\s", "", values["compte_debit"])
        if not rib_ok(values["compte_debit"]):
            raise HTTPException(status_code=422, detail="Le compte à débiter est incorrect : 20 chiffres (la clé ne correspond pas).")
        if not values["banque_debit"]:
            raise HTTPException(status_code=422, detail="Saisissez la banque à laquelle la lettre est adressée.")
    else:
        values["compte_debit"] = values["banque_debit"] = ""
    try:
        db.execute(text(DDL))
        if code != 0 and db.execute(text('SELECT 1 FROM dbo."TCompagnie" WHERE code_compagnie = :c'), {"c": code}).first() is None:
            raise HTTPException(status_code=404, detail=f"La compagnie {code} n’existe pas.")
        db.execute(text(
            f'INSERT INTO dbo."TOrdreVirementCompte" (code_compagnie, {", ".join(FIELDS)}, update_user, update_date) '
            f'VALUES (:code, {", ".join(":" + key for key in FIELDS)}, :user, now()) ON CONFLICT (code_compagnie) DO UPDATE SET '
            + ", ".join(f"{key} = EXCLUDED.{key}" for key in (*FIELDS, "update_user", "update_date"))
        ), {**values, "code": code, "user": str(user.get("sub", ""))[:50]})
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return values
