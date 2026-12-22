"""Module « Bilan annuel » (module 410, for the users given it in Access users): the yearly états financiers and impôt sur le revenu of the agent, as the
accountant's workbook (BILAN 2024: compte d'exploitation, résultat de l'exercice, tableau récap des certificats RS,
tableau des amortissements, récap des déclarations fiscales).

What the app holds is read here, for the year and the year before (its column N-1):

- the frais généraux of the year by type (TDepense, Typ_dep 'D', D01..D16): the charges of the compte d'exploitation;
- the commissions received from the companies (Typ_dep 'E', the « RCOMM <compagnie> » types E02..E10, each row one
  feuille de caisse: « COM FC GAT DU 15/01/2024 »): the net after the companies' RS of 10 %, so the chiffre d'affaires
  of a row is net / 0.9 and its RS the difference (the certificats de retenue);
- the monthly déclarations saved in module 405 (dbo."TDeclarationImpot"), when there are.

What it does not hold (salaire imposable of the year, RS + FOPROLOS declared, the immobilisations, the report of the
year before…) is typed in the module and kept per year in dbo."TBilan" (app table, not in the old software, untouched
by the .BAK syncs). The arithmetic of the bilan is done on screen (BilanModal.js), from these figures.
"""
import json
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.routers.access import require_module
from app.database import get_db

router = APIRouter(prefix="/api/bilan", tags=["Bilan annuel"])

RS_RATE = 0.1  # the companies' retenue à la source on the commissions
COMMISSION_TYPES = tuple(f"E{number:02d}" for number in range(2, 11))  # « RCOMM <compagnie> », E01 being entrées diverses
TABLE_DDL = """
CREATE TABLE IF NOT EXISTS dbo."TBilan" (
    annee integer PRIMARY KEY,
    donnees jsonb NOT NULL,
    update_user varchar(50), update_date timestamp NOT NULL DEFAULT now()
)
"""


def _fail(exc: SQLAlchemyError) -> HTTPException:
    return HTTPException(status_code=503, detail=f"Base de données indisponible : {exc.__class__.__name__}.")


def _company(label: str) -> str:
    """« RCOMM BH ASSURANCE  W. JEMMALI » -> « BH ASSURANCE »."""
    name = " ".join(str(label or "").split())
    if name.upper().startswith("RCOMM "):
        name = name[6:]
    for suffix in (" W. JEMMALI", " M. JEMMALI"):
        if name.upper().endswith(suffix):
            name = name[: -len(suffix)]
    return name.strip()


def year_data(db: Session, annee: int) -> dict[str, Any]:
    """The figures the app holds for a year: frais by type, certificate lines, sums of the saved monthly déclarations."""
    params = {"d": date(annee, 1, 1), "f": date(annee + 1, 1, 1)}
    frais = {row["code"]: round(float(row["total"] or 0), 3) for row in db.execute(text(
        'SELECT TRIM(code_type) AS code, SUM(mont_dep) AS total FROM dbo."TDepense" '
        "WHERE TRIM(\"Typ_dep\") = 'D' AND date_dep >= :d AND date_dep < :f GROUP BY TRIM(code_type)"), params).mappings().all()}
    names = {row["code"]: _company(row["libelle"]) for row in db.execute(text(
        "SELECT TRIM(code_type) AS code, TRIM(libelle) AS libelle FROM dbo.ttype_dep WHERE TRIM(code_type) = ANY(:codes)"),
        {"codes": list(COMMISSION_TYPES)}).mappings().all()}
    certificats = []
    for row in db.execute(text(
        'SELECT TRIM(code_type) AS code, date_dep::date AS jour, TRIM(objet_dep) AS libelle, mont_dep AS net FROM dbo."TDepense" '
        "WHERE TRIM(\"Typ_dep\") = 'E' AND TRIM(code_type) = ANY(:codes) AND date_dep >= :d AND date_dep < :f "
        "ORDER BY TRIM(code_type), date_dep, num_dep"), {**params, "codes": list(COMMISSION_TYPES)}).mappings().all():
        net = round(float(row["net"] or 0), 3)
        brut = round(net / (1 - RS_RATE), 3)
        certificats.append({"code_type": row["code"], "compagnie": names.get(row["code"]) or row["code"], "date": row["jour"].isoformat(),
                            "libelle": row["libelle"] or "", "brut": brut, "rs": round(brut - net, 3), "net": net})
    declarations = None
    exists = db.execute(text("SELECT to_regclass('dbo.\"TDeclarationImpot\"') IS NOT NULL")).scalar()
    if exists:
        row = db.execute(text(
            'SELECT COUNT(*) AS mois, SUM(salaire_brut) AS salaire_brut, SUM(salaire_imposable) AS salaire_imposable, '
            'SUM(irpp) AS irpp, SUM(css) AS css, SUM(FLOOR(ROUND(salaire_brut * 10, 6)) / 1000) AS foprolos '
            'FROM dbo."TDeclarationImpot" WHERE mois LIKE :y'), {"y": f"{annee}-%"}).mappings().first()
        if row and row["mois"]:
            declarations = {key: (int(value) if key == "mois" else round(float(value or 0), 3)) for key, value in dict(row).items()}
    return {"annee": annee, "frais": frais, "certificats": certificats, "declarations": declarations}


def _saved(db: Session, annee: int) -> dict[str, Any] | None:
    row = db.execute(text('SELECT donnees, update_user, update_date FROM dbo."TBilan" WHERE annee = :a'), {"a": annee}).mappings().first()
    if not row:
        return None
    return {"annee": annee, "donnees": row["donnees"], "update_user": (row["update_user"] or "").strip(),
            "update_date": row["update_date"].isoformat(timespec="minutes") if row["update_date"] else None}


@router.get("")
def get_bilan(annee: int = Query(..., ge=2000, le=2100), _: dict[str, Any] = Depends(require_module("410")), db: Session = Depends(get_db)) -> dict[str, Any]:
    """The year's figures from the app and those of the year before, the inputs saved for both years (null: not saved),
    and the déclarant of the latest monthly déclaration (module 405), to start a year not saved yet."""
    try:
        db.execute(text(TABLE_DDL))
        db.commit()
        current, previous = year_data(db, annee), year_data(db, annee - 1)
        saved, saved_previous = _saved(db, annee), _saved(db, annee - 1)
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
    return {"annee": annee, "donnees": current, "donnees_precedent": previous, "bilan": saved, "bilan_precedent": saved_previous,
            "declarant": declarant}


class Immobilisation(BaseModel):
    date: str = Field(default="", max_length=20)  # the year or the date of acquisition, as typed (« 2024 », « 01/07/2023 »)
    designation: str = Field(min_length=1, max_length=100)
    valeur: float = Field(ge=0)
    taux: float = Field(ge=0, le=1)
    amort_anterieur: float = Field(default=0, ge=0)
    amort_exercice: float | None = Field(default=None, ge=0)  # null: valeur × taux, within what is left to amortize


class BilanIn(BaseModel):
    annee: int = Field(ge=2000, le=2100)
    declarant: str = Field(default="", max_length=100)
    matricule_fiscal: str = Field(default="", max_length=50)
    adresse: str = Field(default="", max_length=200)
    # the year's déclarations: null = the sums of the months saved in module 405
    salaire_imposable: float | None = Field(default=None, ge=0)
    rs_foprolos: float | None = Field(default=None, ge=0)  # total RS declared (salaires, CSS, honoraires, achats) + FOPROLOS
    foprolos: float | None = Field(default=None, ge=0)
    # a line of the compte d'exploitation kept as typed instead of computed (null: computed)
    revenus: float | None = Field(default=None, ge=0)
    achats: float | None = Field(default=None, ge=0)
    personnel: float | None = Field(default=None, ge=0)
    dotations: float | None = Field(default=None, ge=0)
    autres_charges: float | None = Field(default=None, ge=0)
    revenus_placement: float = Field(default=0, ge=0)  # produits des placements (intérêts), typed
    autres_gains: float = Field(default=0, ge=0)
    autres_pertes: float = Field(default=0, ge=0)
    elements_extraordinaires: float = 0
    report_anterieur: float | None = None  # null: the report of the year before's saved bilan
    report_reference: str = Field(default="", max_length=100)
    immobilisations: list[Immobilisation] = Field(default_factory=list, max_length=200)


@router.put("")
def save_bilan(payload: BilanIn, user: dict[str, Any] = Depends(require_module("410")), db: Session = Depends(get_db)) -> dict[str, Any]:
    data = payload.model_dump(exclude={"annee"})
    for key in ("declarant", "matricule_fiscal", "adresse", "report_reference"):
        data[key] = data[key].strip()
    try:
        db.execute(text(TABLE_DDL))
        db.execute(text(
            'INSERT INTO dbo."TBilan" (annee, donnees, update_user, update_date) '
            "VALUES (:a, CAST(:d AS jsonb), :u, now() AT TIME ZONE 'Africa/Tunis') "
            "ON CONFLICT (annee) DO UPDATE SET donnees = EXCLUDED.donnees, update_user = EXCLUDED.update_user, update_date = EXCLUDED.update_date"),
            {"a": payload.annee, "d": json.dumps(data), "u": str(user.get("sub", ""))[:50]})
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"annee": payload.annee, "enregistre": True}
