"""Module « Acompte provisionnel » (module 416, for the users given it in Access users): the déclaration of each of the three
acomptes provisionnels of a year, as the paper form of the Direction Générale des Impôts (التصريح بالقسط الاحتياطي):

- (I) 30 % of the base: the impôt of the year before (typed, or taken from its Bilan annuel);
- (II) what is deducted: the excédent of the déclaration annuelle, the retenues à la source suffered (the certificats RS
  of the compagnies, listed in an annex: « déclarées en 3ème acompte provisionnel décembre 2026 »), the avances of 10 % /
  1 %, the excédent of the acompte before, the acompte already paid (rectificative);
- (III) = I − II: to pay, or an excédent carried to the next acompte.

The certificats offered are the commissions received from the compagnies in the year (the « RCOMM » frais of the feuilles
de caisse, as in the Bilan annuel: net ÷ 0,9); each one is declared in one acompte only. Lines may be corrected (a 20 %
retenue on the vie) or typed. One row per year and acompte in dbo."TAcompteProvisionnel" (app table, not in the old
software, untouched by the .BAK syncs).
"""
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_db
from app.routers.access import require_module
from app.routers.bilan import year_data

router = APIRouter(prefix="/api/acompte-provisionnel", tags=["Acompte provisionnel"])

MODULE = "416"
TABLE_DDL = """
CREATE TABLE IF NOT EXISTS dbo."TAcompteProvisionnel" (
    annee integer NOT NULL,
    numero smallint NOT NULL,
    donnees jsonb NOT NULL,
    update_user varchar(50), update_date timestamp NOT NULL DEFAULT now(),
    PRIMARY KEY (annee, numero)
)
"""


def _fail(exc: SQLAlchemyError) -> HTTPException:
    return HTTPException(status_code=503, detail=f"Base de données indisponible : {exc.__class__.__name__}.")


def certificate_key(item: dict[str, Any]) -> str:
    """The same commission line every time it is read (to know in which acompte it was declared)."""
    return f"{item['code_type']}|{item['date']}|{item['libelle']}|{item['net']:.3f}"


@router.get("")
def get_acompte(annee: int = Query(..., ge=2000, le=2100), numero: int = Query(..., ge=1, le=3),
                _: dict[str, Any] = Depends(require_module(MODULE)), db: Session = Depends(get_db)) -> dict[str, Any]:
    """The acompte as saved (null: not yet), the other acomptes saved (the certificats they declared, their result), the
    commissions of the year (certificats RS) and the déclarant of the latest monthly déclaration."""
    try:
        db.execute(text(TABLE_DDL))
        db.commit()
        saved = None
        others = []
        for row in db.execute(text('SELECT annee, numero, donnees, update_user, update_date FROM dbo."TAcompteProvisionnel" '
                                   'WHERE annee IN (:a, :p) ORDER BY annee, numero'), {"a": annee, "p": annee - 1}).mappings().all():
            item = {"annee": row["annee"], "numero": row["numero"], "donnees": row["donnees"], "update_user": (row["update_user"] or "").strip(),
                    "update_date": row["update_date"].isoformat(timespec="minutes") if row["update_date"] else None}
            if row["annee"] == annee and row["numero"] == numero:
                saved = item
            else:
                others.append(item)
        certificats = [{**item, "cle": certificate_key(item)} for item in year_data(db, annee)["certificats"]]
        declarant = None
        if db.execute(text("SELECT to_regclass('dbo.\"TDeclarationImpot\"') IS NOT NULL")).scalar():
            row = db.execute(text('SELECT TRIM(declarant) AS declarant, TRIM(matricule_fiscal) AS matricule_fiscal, TRIM(adresse) AS adresse '
                                  'FROM dbo."TDeclarationImpot" ORDER BY mois DESC LIMIT 1')).mappings().first()
            declarant = dict(row) if row else None
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    finally:
        db.rollback()
    return {"annee": annee, "numero": numero, "acompte": saved, "autres": others, "certificats": certificats, "declarant": declarant}


class Certificat(BaseModel):
    cle: str = Field(default="", max_length=200)  # a commission of the app (empty: typed)
    date: str = Field(default="", max_length=40)  # « 30/09/2026 », « Du 15-08 au 15-09-2026 », « 2025 »
    organisme: str = Field(min_length=1, max_length=60)
    brut: float = Field(ge=0)
    retenue: float = Field(ge=0)


class AcompteIn(BaseModel):
    annee: int = Field(ge=2000, le=2100)
    numero: int = Field(ge=1, le=3)
    code_declaration: str = Field(default="0", pattern="^[0-3]$")  # 0 spontanée, 1 régularisation, 2 rectificative, 3 taxation d'office
    declarant: str = Field(default="", max_length=100)
    matricule_fiscal: str = Field(default="", max_length=50)
    adresse: str = Field(default="", max_length=200)
    code_postal: str = Field(default="", max_length=10)
    activite: str = Field(default="", max_length=100)
    code_tva: str = Field(default="", max_length=5)  # « N »
    code_categorie: str = Field(default="", max_length=5)  # « P »
    registre_commerce: str = Field(default="", max_length=30)
    resultat: str = Field(default="R", pattern="^[RK]$")  # ر bénéfice / خ perte of the year before
    base: float = Field(ge=0)  # the impôt of the year before
    plus_value: float = Field(default=0, ge=0)  # base théorique = base + moins-value − plus-value (note 4 of the form)
    moins_value: float = Field(default=0, ge=0)
    excedent_declaration: float = Field(default=0, ge=0)
    avance_10: float = Field(default=0, ge=0)
    avance_alcool: float = Field(default=0, ge=0)  # avance on the sales of boissons alcoolisées (télédéclaration)
    avance_1: float = Field(default=0, ge=0)
    excedent_precedent: float = Field(default=0, ge=0)
    acompte_paye: float = Field(default=0, ge=0)
    penalites: float = Field(default=0, ge=0)  # الخطايا
    certificats: list[Certificat] = Field(default_factory=list, max_length=300)


@router.put("")
def save_acompte(payload: AcompteIn, user: dict[str, Any] = Depends(require_module(MODULE)), db: Session = Depends(get_db)) -> dict[str, Any]:
    data = payload.model_dump(exclude={"annee", "numero"})
    keys = [item["cle"] for item in data["certificats"] if item["cle"]]
    if len(keys) != len(set(keys)):
        raise HTTPException(status_code=422, detail="Un certificat est compté deux fois.")
    try:
        db.execute(text(TABLE_DDL))
        # a certificat of the app is declared in one acompte only
        for row in db.execute(text('SELECT annee, numero, donnees FROM dbo."TAcompteProvisionnel" WHERE NOT (annee = :a AND numero = :n)'),
                              {"a": payload.annee, "n": payload.numero}).mappings().all():
            used = {item.get("cle") for item in (row["donnees"] or {}).get("certificats", []) if item.get("cle")}
            twice = used.intersection(keys)
            if twice:
                raise HTTPException(status_code=409, detail=f"{len(twice)} certificat(s) déjà déclaré(s) dans l’acompte n° {row['numero']} de {row['annee']}.")
        db.execute(text(
            'INSERT INTO dbo."TAcompteProvisionnel" (annee, numero, donnees, update_user, update_date) '
            "VALUES (:a, :n, CAST(:d AS jsonb), :u, now() AT TIME ZONE 'Africa/Tunis') "
            "ON CONFLICT (annee, numero) DO UPDATE SET donnees = EXCLUDED.donnees, update_user = EXCLUDED.update_user, update_date = EXCLUDED.update_date"),
            {"a": payload.annee, "n": payload.numero, "d": json.dumps(data), "u": str(user.get("sub", ""))[:50]})
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"annee": payload.annee, "numero": payload.numero, "enregistre": True}
