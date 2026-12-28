"""Module « Déclaration mensuelle d'impôt » (a module as the others, for the users who have it): the agency's monthly tax return, as the paper one.

- R/S salaire: salaire brut, salaire imposable, IRPP and the Contribution Sociale de Solidarité, typed each month (the
  app has no payroll).
- TFP (2 %) and FOPROLOS (1 %) of the salaire brut, TCL (0.2 %) of the chiffre d'affaires: computed (cut to the millime).
- Chiffre d'affaires: one line per feuille de caisse of the month (a company and a day where something was comptabilisé),
  its « Montant à déclarer » as the feuille de caisse computes it (the net commission before its RS), or the amount kept
  by the user on the feuille (± 1 DT, dbo."TFeuilleCaisseAjust"). The lines may be corrected and saved with the month.

- Other retenues à la source, typed each month and added to the IRPP to pay: the loyers of Tunis and of Hammamet, a
  service (its objet and its amount) and the revenus de placement. The column irpp stays the RS on the salaires (the
  Bilan and the Déclaration employeur read it as such).

dbo."TDeclarationImpot" (app table, not in the old software, untouched by the .BAK syncs) keeps one row per month.
"""
import json
import math
from collections import defaultdict
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import require_current_user
from app.database import get_db
from app.routers.journaux import ADJUSTMENT_DDL, CASH_EXPENSES_SQL, HORS_CAISSE_DDL, CASH_RECEIPTS_SQL, EXCLUDED_COMPANIES

router = APIRouter(prefix="/api/declaration-impot", tags=["Déclaration mensuelle d'impôt"])

RS_RATE = 0.1  # as the feuille de caisse
TABLE_DDL = """
CREATE TABLE IF NOT EXISTS dbo."TDeclarationImpot" (
    mois char(7) PRIMARY KEY,
    declarant varchar(100), matricule_fiscal varchar(50), adresse varchar(200),
    salaire_brut numeric(14, 3) NOT NULL DEFAULT 0, salaire_imposable numeric(14, 3) NOT NULL DEFAULT 0,
    irpp numeric(14, 3) NOT NULL DEFAULT 0, css numeric(14, 3) NOT NULL DEFAULT 0,
    lignes jsonb,
    update_user varchar(50), update_date timestamp NOT NULL DEFAULT now()
)
"""
# the other retenues à la source (added after the first months were saved: 0 for those)
RS_DDL = """ALTER TABLE dbo."TDeclarationImpot"
    ADD COLUMN IF NOT EXISTS rs_loyer_tunis numeric(14, 3) NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS rs_loyer_hammamet numeric(14, 3) NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS rs_service_objet varchar(100),
    ADD COLUMN IF NOT EXISTS rs_service numeric(14, 3) NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS rs_placement numeric(14, 3) NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS rs_exclus jsonb"""
# the articles whose case is unchecked: their montant is kept but not declared (not added to the IRPP)
RS_KEYS = ("rs_loyer_tunis", "rs_loyer_hammamet", "rs_placement", "rs_service")


def _fail(exc: SQLAlchemyError) -> HTTPException:
    return HTTPException(status_code=503, detail=f"Base de données indisponible : {exc.__class__.__name__}.")


def _month(mois: str) -> tuple[date, date]:
    year, month = (int(part) for part in mois.split("-"))
    if not 1 <= month <= 12:
        raise HTTPException(status_code=422, detail="Mois invalide.")
    first = date(year, month, 1)
    last = date(year + month // 12, month % 12 + 1, 1).toordinal() - 1
    return first, date.fromordinal(last)


def js_round(value: float) -> float:
    """Rounded to the millime as the feuille de caisse does in the browser (Math.round: halves up), so the montant à
    déclarer here is the one its Détails page shows."""
    return math.floor(value * 1000 + 0.5) / 1000


def _rs(value: float) -> float:
    return js_round(value * RS_RATE)


def a_declarer(commission: float, comm_ristourne: float) -> float:
    """The « Montant à déclarer » of a feuille de caisse (same formula as its Détails page)."""
    nette = commission + _rs(comm_ristourne) - comm_ristourne - _rs(commission)
    return js_round(nette / (1 - RS_RATE))


def cut(value: float) -> float:
    """A tax cut to the millime, as the paper return (4 954,464 × 1 % = 49,544)."""
    return math.floor(round(value * 1000, 6)) / 1000


def _derive(sql: str, pairs: list[tuple[str, str]]) -> str:
    for old, new in pairs:
        if sql.count(old) != 1:
            raise RuntimeError(f"Requête de la feuille de caisse modifiée : « {old[:40]} » introuvable.")
        sql = sql.replace(old, new)
    return sql


# The feuille de caisse queries of journaux.py for every company at once (one pass over the month instead of one per company).
RECEIPTS_ALL_SQL = _derive(CASH_RECEIPTS_SQL, [
    ("SELECT l.jour, COUNT(", "SELECT p.code_compagnie, l.jour, COUNT("),
    ("WHERE p.code_compagnie = :compagnie\nGROUP BY l.jour ORDER BY l.jour", "GROUP BY p.code_compagnie, l.jour"),
])
EXPENSES_ALL_SQL = _derive(CASH_EXPENSES_SQL, [
    ("    SELECT d.num_dep, TRIM(", "    SELECT p.code_compagnie, d.num_dep, TRIM("),
    ("WHERE p.code_compagnie = :compagnie AND TRIM", "WHERE TRIM"),
    ("SELECT d.num_dep, d.nature, d.jour", "SELECT d.code_compagnie, d.num_dep, d.nature, d.jour"),
])


def _feuilles(db: Session, debut: date, fin: date) -> list[dict[str, Any]]:
    companies = {int(row["code_compagnie"]): row["nom"] or f"Compagnie {row['code_compagnie']}" for row in db.execute(text(
        'SELECT code_compagnie, TRIM(nom_compagnie) AS nom FROM dbo."TCompagnie" '
        "WHERE UPPER(TRIM(COALESCE(nom_compagnie, ''))) <> ALL(:excluded)"), {"excluded": EXCLUDED_COMPANIES}).mappings().all()}
    db.execute(text(ADJUSTMENT_DDL))
    db.execute(text(HORS_CAISSE_DDL))
    adjusted = {(int(row["code_compagnie"]), row["jour"]): row for row in db.execute(text(
        'SELECT * FROM dbo."TFeuilleCaisseAjust" WHERE jour BETWEEN :d AND :f'), {"d": debut, "f": fin}).mappings().all()}
    db.execute(text("SET LOCAL enable_nestloop = off"))  # as the feuille de caisse (planner issue on the legacy tables)
    params = {"debut": debut, "fin": fin}
    days: dict[tuple[int, date], dict[str, float]] = defaultdict(lambda: {"commission": 0.0, "comm_ristourne": 0.0})
    for row in db.execute(text(RECEIPTS_ALL_SQL), params).mappings().all():
        if row["code_compagnie"] is not None and int(row["code_compagnie"]) in companies:
            days[(int(row["code_compagnie"]), row["jour"])]["commission"] += float(row["commission"] or 0)
    for row in db.execute(text(EXPENSES_ALL_SQL), params).mappings().all():
        if row["code_compagnie"] is not None and int(row["code_compagnie"]) in companies:
            day = days[(int(row["code_compagnie"]), row["jour"])]
            if row["nature"] == "R":
                day["comm_ristourne"] += float(row["d_com"] or 0)
    lines: list[dict[str, Any]] = []
    for (code, jour), day in days.items():
        montant = a_declarer(day["commission"], day["comm_ristourne"])
        kept = adjusted.get((code, jour))
        # the amount kept on the feuille, while the feuille still computes the same one
        if kept is not None and abs(float(kept["a_declarer_calcule"]) - montant) < 0.0005:
            montant = float(kept["a_declarer"])
        lines.append({"compagnie": companies[code], "code_compagnie": code, "jour": jour.isoformat(), "montant": montant})
    lines.sort(key=lambda line: (line["jour"], line["compagnie"]))
    return lines


def _plain(row: Any) -> dict[str, Any]:
    out = dict(row)
    for key, value in out.items():
        if value.__class__.__name__ == "Decimal":
            out[key] = float(value)
        elif isinstance(value, str):
            out[key] = value.strip()
    return out


@router.get("")
def get_declaration(mois: str = Query(..., pattern=r"^\d{4}-\d{2}$"), _: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """The month's saved figures (null: not saved yet; then `declarant` gives the déclarant and the salaires of the latest
    month saved before, kept until they are modified), and the
    feuilles de caisse of the month with their montant à déclarer."""
    debut, fin = _month(mois)
    try:
        db.execute(text(TABLE_DDL))
        db.execute(text(RS_DDL))
        db.commit()
        row = db.execute(text('SELECT * FROM dbo."TDeclarationImpot" WHERE mois = :m'), {"m": mois}).mappings().first()
        # kept from the latest month: the déclarant, the salaires and the loyers (the same each month); not the service
        # nor the placements
        previous = None if row else db.execute(text(
            'SELECT declarant, matricule_fiscal, adresse, salaire_brut, salaire_imposable, irpp, css, rs_loyer_tunis, rs_loyer_hammamet '
            'FROM dbo."TDeclarationImpot" '
            'WHERE mois < :m ORDER BY mois DESC LIMIT 1'),
            {"m": mois}).mappings().first()
        feuilles = _feuilles(db, debut, fin)
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    finally:
        db.rollback()
    saved = _plain(row) if row else None
    if saved and saved.get("update_date"):
        saved["update_date"] = saved["update_date"].isoformat(timespec="minutes")
    return {"mois": mois, "declaration": saved, "declarant": _plain(previous) if previous else None, "feuilles": feuilles}


class Ligne(BaseModel):
    libelle: str = Field(min_length=1, max_length=150)
    montant: float


class DeclarationIn(BaseModel):
    mois: str = Field(pattern=r"^\d{4}-\d{2}$")
    declarant: str | None = Field(default=None, max_length=100)
    matricule_fiscal: str | None = Field(default=None, max_length=50)
    adresse: str | None = Field(default=None, max_length=200)
    salaire_brut: float = Field(ge=0)
    salaire_imposable: float = Field(ge=0)
    irpp: float = Field(ge=0)
    css: float = Field(ge=0)
    rs_loyer_tunis: float = Field(default=0, ge=0)
    rs_loyer_hammamet: float = Field(default=0, ge=0)
    rs_service_objet: str | None = Field(default=None, max_length=100)
    rs_service: float = Field(default=0, ge=0)
    rs_placement: float = Field(default=0, ge=0)
    rs_exclus: list[str] = Field(default_factory=list, max_length=4)
    # the chiffre d'affaires lines as corrected by the user; null: the feuilles de caisse of the month
    lignes: list[Ligne] | None = Field(default=None, max_length=500)


@router.put("")
def save_declaration(payload: DeclarationIn, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    _month(payload.mois)
    values = {
        "m": payload.mois, "d": (payload.declarant or "").strip() or None, "mf": (payload.matricule_fiscal or "").strip() or None,
        "a": (payload.adresse or "").strip() or None, "sb": round(payload.salaire_brut, 3), "si": round(payload.salaire_imposable, 3),
        "i": round(payload.irpp, 3), "c": round(payload.css, 3), "u": str(user.get("sub", ""))[:50],
        "lt": round(payload.rs_loyer_tunis, 3), "lh": round(payload.rs_loyer_hammamet, 3), "rp": round(payload.rs_placement, 3),
        # a service without its objet is not declared
        "so": (payload.rs_service_objet or "").strip() or None,
        "rv": round(payload.rs_service, 3) if (payload.rs_service_objet or "").strip() else 0,
        "x": json.dumps(sorted({key for key in payload.rs_exclus if key in RS_KEYS})),
        "l": None if payload.lignes is None else json.dumps([{"libelle": line.libelle.strip(), "montant": round(line.montant, 3)} for line in payload.lignes]),
    }
    try:
        db.execute(text(TABLE_DDL))
        db.execute(text(RS_DDL))
        db.execute(text(
            'INSERT INTO dbo."TDeclarationImpot" (mois, declarant, matricule_fiscal, adresse, salaire_brut, salaire_imposable, irpp, css, '
            'rs_loyer_tunis, rs_loyer_hammamet, rs_service_objet, rs_service, rs_placement, rs_exclus, lignes, update_user, update_date) '
            "VALUES (:m, :d, :mf, :a, :sb, :si, :i, :c, :lt, :lh, :so, :rv, :rp, CAST(:x AS jsonb), CAST(:l AS jsonb), :u, now() AT TIME ZONE 'Africa/Tunis') "
            "ON CONFLICT (mois) DO UPDATE SET declarant = EXCLUDED.declarant, matricule_fiscal = EXCLUDED.matricule_fiscal, adresse = EXCLUDED.adresse, "
            "salaire_brut = EXCLUDED.salaire_brut, salaire_imposable = EXCLUDED.salaire_imposable, irpp = EXCLUDED.irpp, css = EXCLUDED.css, "
            "rs_loyer_tunis = EXCLUDED.rs_loyer_tunis, rs_loyer_hammamet = EXCLUDED.rs_loyer_hammamet, rs_service_objet = EXCLUDED.rs_service_objet, "
            "rs_service = EXCLUDED.rs_service, rs_placement = EXCLUDED.rs_placement, rs_exclus = EXCLUDED.rs_exclus, "
            "lignes = EXCLUDED.lignes, update_user = EXCLUDED.update_user, update_date = EXCLUDED.update_date"), values)
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"mois": payload.mois, "enregistre": True}
