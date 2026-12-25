"""Module « Déclaration employeur » (module 415, for the users given it in Access users): the agency's yearly déclaration
de l'employeur, two annexes typed through the year:

- Salaires: one line per employee (identifiant, nom, adresse, période) with, for each month, the salaire brut, the CNSS
  (brut × 9,66 % unless typed), the salaire imposable (brut − CNSS unless typed), the retenue IRPP and the Contribution Sociale de Solidarité (the net servi is imposable − IRPP − CSS).
- Loyers: one line per bailleur (identifiant, nom, adresse, local, taux de retenue) with the loyer brut of each month
  (the retenue à la source is brut × taux, the net servi brut − retenue).

The app has no payroll and no bailleur file: these figures are typed and kept per year in dbo."TDeclarationEmployeur"
(app table, not in the old software, untouched by the .BAK syncs). To check them, what the app already holds is read
for the year: the sums of the monthly déclarations (module 405, dbo."TDeclarationImpot") and the salaires (D01) and
loyers (D13 « LOYER ») paid in the frais généraux — those are net amounts, often several employees in one line.
"""
import json
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_db
from app.routers.access import require_module

router = APIRouter(prefix="/api/declaration-employeur", tags=["Déclaration employeur"])

MODULE = "415"
TABLE_DDL = """
CREATE TABLE IF NOT EXISTS dbo."TDeclarationEmployeur" (
    annee integer PRIMARY KEY,
    donnees jsonb NOT NULL,
    update_user varchar(50), update_date timestamp NOT NULL DEFAULT now()
)
"""


def _fail(exc: SQLAlchemyError) -> HTTPException:
    return HTTPException(status_code=503, detail=f"Base de données indisponible : {exc.__class__.__name__}.")


def app_figures(db: Session, annee: int) -> dict[str, Any]:
    """What the app holds for the year, by month (1..12): the monthly déclarations saved in module 405 and the salaires /
    loyers paid in the frais généraux (net, as typed there)."""
    params = {"d": date(annee, 1, 1), "f": date(annee + 1, 1, 1)}
    declarations: dict[int, dict[str, float]] = {}
    if db.execute(text("SELECT to_regclass('dbo.\"TDeclarationImpot\"') IS NOT NULL")).scalar():
        for row in db.execute(text(
                'SELECT mois, salaire_brut, salaire_imposable, irpp, css FROM dbo."TDeclarationImpot" WHERE mois LIKE :y ORDER BY mois'),
                {"y": f"{annee}-%"}).mappings().all():
            declarations[int(row["mois"][5:7])] = {key: round(float(row[key] or 0), 3) for key in ("salaire_brut", "salaire_imposable", "irpp", "css")}

    def paid(where: str) -> list[dict[str, Any]]:
        return [{"date": row["jour"].isoformat(), "libelle": row["libelle"] or "", "montant": round(float(row["montant"] or 0), 3)}
                for row in db.execute(text(
                    'SELECT date_dep::date AS jour, TRIM(objet_dep) AS libelle, mont_dep AS montant FROM dbo."TDepense" '
                    f"WHERE TRIM(\"Typ_dep\") = 'D' AND date_dep >= :d AND date_dep < :f AND {where} ORDER BY date_dep, num_dep"), params).mappings().all()]

    return {
        "declarations": [{"mois": month, **values} for month, values in sorted(declarations.items())],
        "salaires_payes": paid("TRIM(code_type) = 'D01'"),
        "loyers_payes": paid("TRIM(code_type) = 'D13' AND objet_dep ILIKE '%LOYER%'"),
    }


def _saved(db: Session, annee: int) -> dict[str, Any] | None:
    row = db.execute(text('SELECT donnees, update_user, update_date FROM dbo."TDeclarationEmployeur" WHERE annee = :a'), {"a": annee}).mappings().first()
    if not row:
        return None
    return {"donnees": row["donnees"], "update_user": (row["update_user"] or "").strip(),
            "update_date": row["update_date"].isoformat(timespec="minutes") if row["update_date"] else None}


@router.get("")
def get_declaration(annee: int = Query(..., ge=2000, le=2100), _: dict[str, Any] = Depends(require_module(MODULE)), db: Session = Depends(get_db)) -> dict[str, Any]:
    """The year as saved (null: not saved), the year before as saved (its employees and bailleurs start a new year), the
    app's figures of the year, and the déclarant of the latest monthly déclaration."""
    try:
        db.execute(text(TABLE_DDL))
        db.commit()
        saved, previous = _saved(db, annee), _saved(db, annee - 1)
        figures = app_figures(db, annee)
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
    return {"annee": annee, "declaration": saved, "precedent": previous, "app": figures, "declarant": declarant}


class MoisSalaire(BaseModel):
    brut: float = Field(default=0, ge=0)
    cnss: float = Field(default=0, ge=0)  # part salariale (brut × 9,66 % unless typed)
    imposable: float = Field(default=0, ge=0)
    irpp: float = Field(default=0, ge=0)
    css: float = Field(default=0, ge=0)
    net: float | None = Field(default=None, ge=0)  # net servi typed; None: imposable − IRPP − CSS


class Salarie(BaseModel):
    identifiant: str = Field(default="", max_length=30)  # CIN / carte de séjour
    nom: str = Field(min_length=1, max_length=100)
    adresse: str = Field(default="", max_length=200)
    situation: str = Field(default="", max_length=50)  # situation familiale, enfants à charge, as typed
    emploi: str = Field(default="", max_length=60)
    archive: bool = False  # no longer employed: kept in this year's déclaration, not taken into the next year
    mois: list[MoisSalaire] = Field(min_length=12, max_length=12)


class Bailleur(BaseModel):
    identifiant: str = Field(default="", max_length=30)  # matricule fiscal or CIN
    nom: str = Field(min_length=1, max_length=100)
    adresse: str = Field(default="", max_length=200)
    local: str = Field(default="", max_length=100)  # the premises rented (« Agence Tunis », « Bureau Hammamet »)
    taux: float = Field(default=10, ge=0, le=100)  # retenue à la source, in %
    mois: list[Annotated[float, Field(ge=0)]] = Field(min_length=12, max_length=12)  # loyer brut of each month


class DeclarationIn(BaseModel):
    annee: int = Field(ge=2000, le=2100)
    declarant: str = Field(default="", max_length=100)
    matricule_fiscal: str = Field(default="", max_length=50)
    adresse: str = Field(default="", max_length=200)
    salaries: list[Salarie] = Field(default_factory=list, max_length=100)
    bailleurs: list[Bailleur] = Field(default_factory=list, max_length=50)


@router.put("")
def save_declaration(payload: DeclarationIn, user: dict[str, Any] = Depends(require_module(MODULE)), db: Session = Depends(get_db)) -> dict[str, Any]:
    data = payload.model_dump(exclude={"annee"})
    for key in ("declarant", "matricule_fiscal", "adresse"):
        data[key] = data[key].strip()
    for group in ("salaries", "bailleurs"):
        for item in data[group]:
            for key, value in item.items():
                if isinstance(value, str):
                    item[key] = value.strip()
    try:
        db.execute(text(TABLE_DDL))
        db.execute(text(
            'INSERT INTO dbo."TDeclarationEmployeur" (annee, donnees, update_user, update_date) '
            "VALUES (:a, CAST(:d AS jsonb), :u, now() AT TIME ZONE 'Africa/Tunis') "
            "ON CONFLICT (annee) DO UPDATE SET donnees = EXCLUDED.donnees, update_user = EXCLUDED.update_user, update_date = EXCLUDED.update_date"),
            {"a": payload.annee, "d": json.dumps(data), "u": str(user.get("sub", ""))[:50]})
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"annee": payload.annee, "enregistre": True}
