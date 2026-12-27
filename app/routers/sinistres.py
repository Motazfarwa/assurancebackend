"""Sinistres: claim files stored in dbo."Sinistre" (the legacy software's table), and the reading of a scanned
constat amiable / déclaration de sinistre (image or PDF) to pre-fill a claim.

The claim number (Num_Sinistre_Agence) follows the legacy rule: year and month of the claim date, then a sequence
of three digits within that month (202610003 = 3rd claim of October 2026).
"""
import json
import re
import unicodedata
from datetime import date, datetime, timedelta
from typing import Any

import anthropic
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import require_current_user
from app.config import settings
from app.database import get_db
from app.text_fields import label_values
from app.routers.assistant import FicheRequest, _gemini_generate, _ocr_space
from app.routers.flotte import check_claim_vehicle, covered_vehicles
from app.routers.journaux import HORS_CAISSE_DDL  # the settlements paid by the compagnie, left out of the feuille de caisse


router = APIRouter(prefix="/api/sinistres", tags=["Sinistres"])

# Editable columns of dbo."Sinistre" and their kind ("text" columns carry their maximum length).
TEXT_COLUMNS = {
    "Num_Sinistre_Agence": 10, "Lieu_Sinistre": 50, "Branche_Sinistre": 20, "Code_Client": 8, "Num_Int": 15, "Num_Imat": 12,
    "Risque": 50, "Num_Sinistre_Compagnie_Assure": 20, "Num_Sinistre_Compagnie_Advers1": 20, "Tiers1": 50,
    "Num_Sinistre_Compagnie_Advers2": 20, "Tiers2": 50, "Type_Sinistre": 50, "Garantie": 50, "Type_Degats": 50, "Degats": 50,
    "Agence": 50, "Observation": 200, "reference": 50, "code_garage": 50, "Num_Int1": 15, "Num_Imat1": 12, "Num_Int2": 15,
    "Num_Imat2": 12, "code_branche": 3, "PC": 1, "classer": 1, "code_assure": 50, "nom_assure": 200, "nom_client": 255, "Code_Agence": 4,
}
INT_COLUMNS = {
    "Code_Type_Branche", "Code_Compagnie_Assure", "Code_Compagnie_Advers1", "Code_Compagnie_Advers2", "Code_Responsabilite",
    "Code_Expert1", "Code_Expert2", "Code_Expert3", "idfamille",
}
BOOL_COLUMNS = {"IDA", "FTUSA", "Regle", "CXP", "Cloture", "Prescription"}
DATE_COLUMNS = {"Date_Saisie", "Date_Sinistre", "Date_FTUSA", "Date_Reglement", "Date_CXP", "Date_Cloture", "Date_Prescription"}
FLOAT_COLUMNS = {
    "Montant_Devis", "Montant_Facture", "Montant_Reglement", "Montant_Rapport", "Montant_Quittance", "mont_cie", "solde",
    "MTVA_Devis", "MTVA_Facture", "MTVA_Rapport",
}
_quittance_column_ready = False


def _ensure_quittance_column(db: Session) -> None:
    """Adds the columns the legacy table lacks: "Montant_Quittance" (amount of the claim's quittance) and nom_client
    (the client's name held on the claim, migration 007), so a database freshly converted from the .BAK works as is."""
    global _quittance_column_ready
    if _quittance_column_ready:
        return
    try:
        db.execute(text('ALTER TABLE dbo."Sinistre" ADD COLUMN IF NOT EXISTS "Montant_Quittance" double precision DEFAULT 0'))
        db.execute(text('ALTER TABLE dbo."Sinistre" ADD COLUMN IF NOT EXISTS nom_client character varying(255)'))
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        return
    _quittance_column_ready = True
EDITABLE = set(TEXT_COLUMNS) | INT_COLUMNS | BOOL_COLUMNS | DATE_COLUMNS | FLOAT_COLUMNS

# The client name and the risk, when the claim does not hold them, come from the client file and the policy.
LIST_COLUMNS = (
    '"Num_Sinistre_Agence", "Date_Saisie", "Date_Sinistre", "Lieu_Sinistre", TRIM("Code_Client") AS "Code_Client", '
    'COALESCE(NULLIF(TRIM(nom_client), \'\'), (SELECT TRIM(c.nom_client) FROM dbo."TClient" c '
    'WHERE TRIM(c.code_client) = TRIM(dbo."Sinistre"."Code_Client") LIMIT 1)) AS nom_client, '
    'COALESCE(NULLIF(TRIM("Risque"), \'\'), (SELECT TRIM(p.risque) FROM dbo."TPolice" p '
    'WHERE TRIM(p.num_int) = TRIM(dbo."Sinistre"."Num_Int") ORDER BY p.effet DESC NULLS LAST LIMIT 1)) AS "Risque", '
    '"Num_Int", "Num_Imat", "Type_Sinistre", "Garantie", "Tiers1", "Code_Compagnie_Assure", "Code_Compagnie_Advers1", "Regle", "Cloture", "Montant_Reglement", '
    '"Montant_Devis", "Code_Expert1", (SELECT TRIM(e."Nom_Prestataire") FROM dbo."TPrestataire" e '
    'WHERE e."Code_Prestataire" = dbo."Sinistre"."Code_Expert1" LIMIT 1) AS nom_expert'
)

# Values the legacy software offers for these free-text columns (completed with what the table already holds).
GARANTIES = ["(Aucun)", "RC", "TR", "COLL", "Dom.Véhicule", "BG", "Vol", "Incendie", "AUTRE"]
TYPES_DEGATS = ["(Aucun)", "Matériel", "Corporel", "Matériel et corporel"]
URGENCES = ["Non Urgent", "Urgent", "Très Urgent"]

# Branch name keywords -> TType_Branche code.
BRANCH_TYPES = [
    ("MALADIE", 12), ("EAUX", 11), ("BRIS", 9), ("ELEC", 8), ("HABITATION", 6), ("MULTIRISQUE", 6), ("ASSISTANCE", 5),
    ("VIE", 4), ("R.C", 3), ("RESPONSABILITE", 3), ("TRANSPORT", 2), ("INCENDIE", 10), ("VOL", 7), ("AUTO", 1),
]


def _plain(row: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in dict(row).items():
        if isinstance(value, (date, datetime)):
            value = value.isoformat()
        elif value.__class__.__name__ == "Decimal":
            value = float(value)
        elif isinstance(value, str):
            value = value.strip()
        out[key] = value
    return out


def _ascii(value: str) -> str:
    return unicodedata.normalize("NFD", value or "").encode("ascii", "ignore").decode().upper()


def _clean_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Form values -> column values, with a French message for anything invalid."""
    clean: dict[str, Any] = {}
    for key, value in data.items():
        if key not in EDITABLE:
            continue
        if value == "" or value is None:
            clean[key] = None
            continue
        try:
            if key in TEXT_COLUMNS:
                clean[key] = str(value).strip()[: TEXT_COLUMNS[key]] or None
            elif key in INT_COLUMNS:
                clean[key] = int(value)
            elif key in FLOAT_COLUMNS:
                clean[key] = float(str(value).replace(",", "."))
            elif key in BOOL_COLUMNS:
                clean[key] = value in (True, 1, "1", "true", "O", "on")
            elif key in DATE_COLUMNS:
                clean[key] = datetime.fromisoformat(str(value)[:19])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"Valeur invalide pour {key} : {value}") from exc
    return clean


def _next_number(db: Session, claim_date: date | None) -> str:
    prefix = (claim_date or date.today()).strftime("%Y%m")
    last = db.execute(
        text('SELECT MAX("Num_Sinistre_Agence") FROM dbo."Sinistre" WHERE "Num_Sinistre_Agence" LIKE :p AND length(TRIM("Num_Sinistre_Agence")) = 9'),
        {"p": f"{prefix}%"},
    ).scalar()
    sequence = int(str(last).strip()[6:]) + 1 if last and str(last).strip()[6:].isdigit() else 1
    return f"{prefix}{sequence:03d}"


def _branch_type(db: Session, code_compagnie: Any, code_branche: Any) -> int | None:
    if not code_compagnie or not code_branche:
        return None
    row = db.execute(
        text('SELECT nom_branche, "Automobile", "Nature_Tarif" FROM dbo."TBranche" WHERE code_compagnie = :c AND TRIM(code_branche) = :b'),
        {"c": code_compagnie, "b": str(code_branche).strip()},
    ).first()
    if row is None:
        return None
    upper = _ascii(row[0] or "")
    found = next((code for keyword, code in BRANCH_TYPES if keyword in upper), None)
    # Branches flagged as motor (or with the motor tariff) are "Auto" whatever their name.
    return found or (1 if (row[1] or "").strip() == "O" or (row[2] or "").strip() == "A" else None)


def _find_policy(db: Session, numero: str | None = None, immat: str | None = None) -> dict[str, Any] | None:
    """Agency policy by internal / policy number, else by registration plate."""
    select_policy = (
        'SELECT TRIM(p.num_int) AS num_int, TRIM(p.num_police) AS num_police, TRIM(p.code_client) AS code_client, c.nom_client, '
        'p.code_compagnie, TRIM(p.code_branche) AS code_branche, TRIM(p.num_imat) AS num_imat, TRIM(p.risque) AS risque, '
        "UPPER(TRIM(p.etat)) AS etat "
        'FROM dbo."TPolice" p LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(p.code_client) '
    )
    row = None
    digits = re.sub(r"\D", "", numero or "")
    if len(digits) >= 5:
        row = db.execute(
            text(select_policy + "WHERE TRIM(p.num_int) = :n OR TRIM(p.num_police) = :n ORDER BY p.effet DESC NULLS LAST LIMIT 1"), {"n": digits}
        ).mappings().first()
    plate = re.sub(r"\s", "", _ascii((immat or "").replace("تونس", "TU")))
    if row is None and len(plate) >= 4:
        row = db.execute(
            text(select_policy + "WHERE REPLACE(UPPER(TRIM(p.num_imat)), ' ', '') = :i ORDER BY (UPPER(TRIM(p.etat)) IN ('AN', 'RV')) DESC, p.effet DESC NULLS LAST LIMIT 1"),
            {"i": plate},
        ).mappings().first()
    vehicle = None
    if row is None and len(plate) >= 4:
        # A vehicle of a fleet: the fleet contract, with the vehicle's client and registration.
        vehicle = db.execute(
            text(
                'SELECT TRIM(f.num_int) AS num_int, TRIM(f.num_imat) AS num_imat, TRIM(f.code_client) AS code_client, c.nom_client, '
                'TRIM(f.risque) AS risque FROM dbo."TPoliceFlotte" f LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(f.code_client) '
                "WHERE REPLACE(UPPER(TRIM(f.num_imat)), ' ', '') = :i ORDER BY (f.date_re IS NULL) DESC, f.effet DESC NULLS LAST LIMIT 1"
            ),
            {"i": plate},
        ).mappings().first()
        if vehicle:
            row = db.execute(text(select_policy + "WHERE TRIM(p.num_int) = :n LIMIT 1"), {"n": vehicle["num_int"]}).mappings().first()
    if row is None:
        return None
    policy = _plain(row)
    if vehicle:
        policy.update({key: vehicle[key] for key in ("num_imat", "code_client", "nom_client")}, risque=vehicle["risque"] or policy["risque"])
    policy["code_type_branche"] = _branch_type(db, policy["code_compagnie"], policy["code_branche"])
    # Fleet contract: the vehicles a claim may name (with their client), chosen in the claim.
    policy["vehicules_flotte"] = [
        {key: item[key] for key in ("ordre", "num_imat", "marque", "code_client", "nom_client", "effet", "date_re", "actif", "risque")}
        for item in covered_vehicles(db, policy["num_int"], None)
    ]
    return policy


# The insured's company is coded in TCompagnie, the opposing one in TCompagnie_Advers: the two numberings differ.
COMPANY_TABLES = {
    "assure": 'SELECT code_compagnie, nom_compagnie FROM dbo."TCompagnie"',
    "advers": 'SELECT "Code_Compagnie_Advers", "Nom_Compagnie_Advers" FROM dbo."TCompagnie_Advers"',
}


def _company_code(db: Session, name: str | None, table: str = "assure") -> int | None:
    wanted = _ascii(name or "").strip()
    if len(wanted) < 2:
        return None
    companies = [(row[0], _ascii(row[1] or "").strip()) for row in db.execute(text(COMPANY_TABLES[table])).all()]
    for code, company in sorted(companies, key=lambda item: -len(item[1])):
        if company and (re.search(rf"\b{re.escape(company)}\b", wanted) or wanted in company):
            return code
    return None


# ---------------------------------------------------------------------------------------------
# Lookups, list, CRUD
# ---------------------------------------------------------------------------------------------
@router.get("/lookups")
def lookups(db: Session = Depends(get_db)) -> dict[str, Any]:
    def rows(sql: str) -> list[Any]:
        return [tuple(row) for row in db.execute(text(sql)).all()]

    used_garanties = [row[0] for row in rows('SELECT DISTINCT TRIM("Garantie") FROM dbo."Sinistre" WHERE TRIM("Garantie") <> \'\'')]
    used_degats = [row[0] for row in rows('SELECT DISTINCT TRIM("Type_Degats") FROM dbo."Sinistre" WHERE TRIM("Type_Degats") <> \'\'')]
    merge = lambda base, extra: base + sorted({value for value in extra if value and value.lower() not in {item.lower() for item in base}})  # noqa: E731
    return {
        "responsabilites": [{"id": r[0], "label": r[1].strip()} for r in rows('SELECT "Code_Responsabilite", "Libelle_Responsabilite" FROM dbo."TResponsabilite" ORDER BY 1')],
        "types_sinistre": [{"id": r[0].strip(), "label": r[0].strip(), "recours": r[1] == "O"} for r in rows('SELECT "TypeSin", "Reco" FROM dbo."TType_Sinistre"')],
        # famille: AUTO (a vehicle, so an immatriculation), IRDS (habitation, incendie, RC…) or MALADIE
        "branches": [{"id": r[0], "label": r[1].strip(), "famille": (r[2] or "").strip().upper()} for r in rows('SELECT "Code_Type_Branche", "Libelle_Type_Branche", "risquesinistre" FROM dbo."TType_Branche" ORDER BY 1')],
        "compagnies": [{"id": r[0], "label": r[1].strip()} for r in rows('SELECT code_compagnie, nom_compagnie FROM dbo."TCompagnie" ORDER BY nom_compagnie')],
        "compagnies_adverses": [
            {"id": r[0], "label": r[1].strip()}
            for r in rows('SELECT "Code_Compagnie_Advers", "Nom_Compagnie_Advers" FROM dbo."TCompagnie_Advers" ORDER BY "Nom_Compagnie_Advers"')
        ],
        # each expert with the branches he works in (RPrestataireBranche), so the claim's branch lists its experts first
        "experts": [{"id": r[0], "label": r[1].strip(), "branches": list(r[2] or [])} for r in rows(
            'SELECT p."Code_Prestataire", p."Nom_Prestataire", ARRAY_REMOVE(ARRAY_AGG(DISTINCT b."Code_Type_Branche"), NULL) '
            'FROM dbo."TPrestataire" p LEFT JOIN dbo."RPrestataireBranche" b ON b."Code_Prestataire" = p."Code_Prestataire" '
            'WHERE p."Code_Famille" = 1 GROUP BY p."Code_Prestataire", p."Nom_Prestataire" ORDER BY p."Nom_Prestataire"')],
        "garages": [{"id": r[0].strip(), "label": r[1].strip()} for r in rows('SELECT "Code_Garage", "Nom_Garage" FROM dbo."TGarage" ORDER BY "Nom_Garage"')],
        "garanties": merge(GARANTIES, used_garanties),
        "types_degats": merge(TYPES_DEGATS, used_degats),
        "etapes": [
            {"id": r[0], "label": (r[1] or "").strip(), "ouverture": (r[2] or "").strip() == "O"}
            for r in rows('SELECT "Code_Etape", "Libelle_Etape", "Etape_Ouverture" FROM dbo."TEtape_Siniste" ORDER BY "Code_Etape"')
        ],
        "urgences": URGENCES,
    }


@router.get("")
def list_sinistres(
    q: str = Query(default="", max_length=60),
    code_client: str = Query(default="", max_length=8),
    nom_client: str = Query(default="", max_length=60),
    statut: str = Query(default="", pattern="^(|en_cours|regle|cloture)$"),
    non_regle: bool = False,
    non_cloture: bool = False,
    date_max: date | None = None,
    code_compagnie: int | None = None,
    type_sinistre: str = Query(default="", max_length=50),
    code_expert: int | None = None,
    date_min: date | None = None,
    numero: str = Query(default="", max_length=20),
    # the step the file has reached (its highest Sinistre_Suivi.Code_Etape), "aucune": a file without any step
    code_etape: str = Query(default="", pattern=r"^(|aucune|\d{1,6})$"),
    limit: int = Query(default=100, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    # "desc": the most recent numbers first (the N° sinistre dropdown)
    ordre: str = Query(default="asc", pattern="^(asc|desc)$"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Claims, most recent first; `q` searches the number, client, policy, plate, third party and expert,
    `statut` keeps the open files (en_cours), the settled ones (regle) or the closed ones (cloture),
    `non_regle` / `non_cloture` keep the files whose "Regle" / "Cloture" column is false or empty (both: both), and `date_max`
    the claims that happened on or before that day, `code_compagnie` the claims whose opposing party is insured by that
    company (Code_Compagnie_Advers1), `type_sinistre` the claims of that type, `code_expert` the claims of that expert
    (Code_Expert1, a TPrestataire), `date_min` the claims that happened on or after that day. `counts` gives, for the same
    search, date, company, type, expert and period, how many files are not settled and not closed."""
    _ensure_quittance_column(db)
    conditions = ["TRUE"]
    params: dict[str, Any] = {"limit": limit, "offset": offset}
    if numero.strip():  # the "N° sinistre" dropdown: the claim numbers starting with what is typed
        conditions.append('TRIM("Num_Sinistre_Agence") ILIKE :numero')
        params["numero"] = numero.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    if statut == "en_cours":
        conditions.append('COALESCE("Cloture", FALSE) = FALSE AND COALESCE("Regle", FALSE) = FALSE')
    elif statut == "regle":
        conditions.append('COALESCE("Regle", FALSE) = TRUE AND COALESCE("Cloture", FALSE) = FALSE')
    elif statut == "cloture":
        conditions.append('COALESCE("Cloture", FALSE) = TRUE')
    if code_client.strip():
        conditions.append('TRIM("Code_Client") = :code')
        params["code"] = code_client.strip()
    if nom_client.strip():
        # The name held on the claim or, when it has none, the one of the client file.
        conditions.append(
            '(nom_client ILIKE :nom OR EXISTS (SELECT 1 FROM dbo."TClient" c '
            'WHERE TRIM(c.code_client) = TRIM(dbo."Sinistre"."Code_Client") AND c.nom_client ILIKE :nom))'
        )
        params["nom"] = f"%{nom_client.strip()}%"
    if q.strip():
        conditions.append(
            '("Num_Sinistre_Agence" ILIKE :q OR TRIM("Code_Client") = :exact OR nom_client ILIKE :q '
            # The client name shown in the list comes from the client file when the claim does not hold it.
            'OR EXISTS (SELECT 1 FROM dbo."TClient" c WHERE TRIM(c.code_client) = TRIM(dbo."Sinistre"."Code_Client") AND c.nom_client ILIKE :q) '
            'OR "Num_Int" ILIKE :q '
            # ... and the expert's name, from TPrestataire.
            'OR EXISTS (SELECT 1 FROM dbo."TPrestataire" e WHERE e."Code_Prestataire" = dbo."Sinistre"."Code_Expert1" AND e."Nom_Prestataire" ILIKE :q) '
            'OR REPLACE("Num_Imat", \' \', \'\') ILIKE :plate OR "Tiers1" ILIKE :q OR "Num_Sinistre_Compagnie_Assure" ILIKE :q)'
        )
        params.update({"q": f"%{q.strip()}%", "exact": q.strip(), "plate": f"%{re.sub(r'[ ]', '', q.strip())}%"})
    if code_compagnie is not None:
        conditions.append('"Code_Compagnie_Advers1" = :compagnie')
        params["compagnie"] = code_compagnie
    if type_sinistre.strip():
        conditions.append('TRIM("Type_Sinistre") = :type_sinistre')
        params["type_sinistre"] = type_sinistre.strip()
    if code_expert is not None:
        conditions.append('"Code_Expert1" = :expert')
        params["expert"] = code_expert
    if date_min is not None:
        conditions.append('"Date_Sinistre" >= :date_min')
        params["date_min"] = date_min
    if date_max is not None:
        conditions.append('"Date_Sinistre" < :date_after')
        params["date_after"] = date.fromordinal(date_max.toordinal() + 1)  # the whole day, whatever the time
    if code_etape:
        # one grouped read of the suivi (hashed), not a lookup per file
        if code_etape == "aucune":
            conditions.append('TRIM("Num_Sinistre_Agence") NOT IN (SELECT TRIM(s."Num_Sinistre_Agence") FROM dbo."Sinistre_Suivi" s '
                              'WHERE s."Code_Etape" IS NOT NULL AND s."Num_Sinistre_Agence" IS NOT NULL)')
        else:
            conditions.append('TRIM("Num_Sinistre_Agence") IN (SELECT TRIM(s."Num_Sinistre_Agence") FROM dbo."Sinistre_Suivi" s '
                              'WHERE s."Num_Sinistre_Agence" IS NOT NULL GROUP BY 1 HAVING MAX(s."Code_Etape") = :etape)')
            params["etape"] = int(code_etape)
    # The counts follow the search, the date, the company, the type, the expert, the step and the period, not the status filters.
    counted = " AND ".join(conditions)
    # A file whose "Regle" / "Cloture" is empty (26 files saved in 2023) is not settled / not closed either.
    if non_regle:
        conditions.append('COALESCE("Regle", FALSE) = FALSE')
    if non_cloture:
        conditions.append('COALESCE("Cloture", FALSE) = FALSE')
    where = " AND ".join(conditions)
    try:
        counts = db.execute(
            text(
                'SELECT COUNT(*) FILTER (WHERE COALESCE("Regle", FALSE) = FALSE) AS non_regle, '
                'COUNT(*) FILTER (WHERE COALESCE("Cloture", FALSE) = FALSE) AS non_cloture '
                f'FROM dbo."Sinistre" WHERE {counted}'
            ),
            params,
        ).mappings().first()
        total = db.execute(text(f'SELECT COUNT(*) FROM dbo."Sinistre" WHERE {where}'), params).scalar()
        rows = db.execute(
            text(f'SELECT {LIST_COLUMNS} FROM dbo."Sinistre" WHERE {where} ORDER BY LENGTH(TRIM("Num_Sinistre_Agence")) {"DESC" if ordre == "desc" else ""}, TRIM("Num_Sinistre_Agence") {"DESC" if ordre == "desc" else ""} LIMIT :limit OFFSET :offset'),
            params,
        ).mappings().all()
        items = [_plain(row) for row in rows]
        # The step each file has reached: its highest step (Sinistre_Suivi.Code_Etape) and its libellé (TEtape_Siniste),
        # for the list "Répartis par étape".
        numbers = [str(item.get("Num_Sinistre_Agence") or "").strip() for item in items]
        steps = {
            row[0]: (row[1], row[2]) for row in db.execute(text(
                'SELECT DISTINCT ON (TRIM(s."Num_Sinistre_Agence")) TRIM(s."Num_Sinistre_Agence"), s."Code_Etape", TRIM(e."Libelle_Etape") '
                'FROM dbo."Sinistre_Suivi" s LEFT JOIN dbo."TEtape_Siniste" e ON e."Code_Etape" = s."Code_Etape" '
                'WHERE TRIM(s."Num_Sinistre_Agence") = ANY(CAST(:numbers AS text[])) AND s."Code_Etape" IS NOT NULL '
                'ORDER BY TRIM(s."Num_Sinistre_Agence"), s."Code_Etape" DESC'
            ), {"numbers": numbers}).all()
        } if numbers else {}
        for item, number in zip(items, numbers):
            item["code_etape"], item["libelle_etape"] = steps.get(number, (None, None))
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Lecture des sinistres impossible.") from exc
    return {
        "items": items, "total": total, "limit": limit, "offset": offset,
        "counts": {"non_regle": counts["non_regle"], "non_cloture": counts["non_cloture"]},
    }


@router.get("/next-number")
def next_number(date_sinistre: date | None = None, db: Session = Depends(get_db)) -> dict[str, str]:
    return {"numero": _next_number(db, date_sinistre)}


@router.get("/police")
def policy_for_claim(numero: str = Query(default="", max_length=20), immat: str = Query(default="", max_length=20), db: Session = Depends(get_db)) -> dict[str, Any]:
    """The insured's policy (by number or plate): client, company, branch and risk to fill the claim."""
    policy = _find_policy(db, numero, immat)
    if policy is None:
        raise HTTPException(status_code=404, detail="Aucune police trouvée pour ce numéro / cette immatriculation.")
    return policy


@router.get("/{numero}")
def get_sinistre(numero: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    _ensure_quittance_column(db)
    row = db.execute(text('SELECT * FROM dbo."Sinistre" WHERE TRIM("Num_Sinistre_Agence") = :n'), {"n": numero.strip()}).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Sinistre introuvable.")
    return _plain(row)


class ReglementIn(BaseModel):
    """The settlement entered when "Réglé" is ticked: a dépense technique (TDepense 'T'), as the legacy claim payments.

    « Réglé par le siège » / « Pris en charge »: the compagnie paid it, not the agency: the N° pièce and the compte banque
    may be left empty, it is never comptabilisé (neither in the feuille de caisse nor in the journal de dépense, see
    dbo."TDepenseHorsCaisse"); it stays a sinistre of the client (état des comptes client)."""
    num_piece: str = Field(default="", max_length=20)
    date_reglement: date
    code_banque: str = Field(default="", max_length=15)
    regle_siege: bool = False
    pris_en_charge: bool = False
    # Mode de dépense (TDepense.mod_dep): C chèque, T traite, V virement, B carte bancaire.
    mod_dep: str = Field(default="C", pattern="^[CTVB]$")
    # Type de dépense (TDepense.Typ_dep): T technique.
    typ_dep: str = Field(default="T", pattern="^T$")
    # Comptabilisé in the feuille de caisse (and the journal de dépense) of the journal day of its date (the 15th, or the
    # last day of the month); otherwise it stays to comptabiliser (as a piece "à verser" not comptabilisée).
    comptabiliser: bool = False

    @property
    def hors_caisse(self) -> bool:
        return self.regle_siege or self.pris_en_charge

    @model_validator(mode="after")
    def _required(self) -> "ReglementIn":
        if self.hors_caisse:
            self.comptabiliser = False  # never in the feuille de caisse
        elif not self.num_piece.strip() or not self.code_banque.strip():
            raise ValueError("N° pièce et compte banque obligatoires")
        return self


def journal_day(day: date) -> date:
    """The journal day of a date: the 15th until the 15th, then the last day of the month."""
    if day.day <= 15:
        return day.replace(day=15)
    following = (day.replace(day=28) + timedelta(days=4)).replace(day=1)
    return following - timedelta(days=1)


def _settlement(payload: dict[str, Any]) -> ReglementIn | None:
    raw = payload.pop("reglement", None)
    if not raw:
        return None
    try:
        return ReglementIn(**raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Règlement : renseignez le N° pièce, la date de règlement, le compte banque et le mode de dépense "
                                                    "(N° pièce et compte facultatifs si réglé par le siège ou pris en charge).") from exc


# Type de la dépense technique of a claim, from its branch (TType_Branche): as the legacy payments.
CLAIM_EXPENSE_TYPES = {1: "T04", 2: "T03", 12: "T06"}  # auto, transport, maladie; any other branch: T05 risques divers


def _store_settlement(db: Session, reglement: ReglementIn, numero: str, login: str) -> None:
    """The claim's settlement as a dépense technique (dbo."TDepense", Typ_dep 'T'), like the legacy "Reglement Sinistre
    Auto" lines: the claim's client and police, the compagnie's claim number, the amount settled, the piece (N° chèque),
    its date, the mode and the agency account (TBanque) it was paid from. It then shows in the Journal de dépense."""
    claim = db.execute(text('SELECT * FROM dbo."Sinistre" WHERE TRIM("Num_Sinistre_Agence") = :n'), {"n": numero.strip()}).mappings().first()
    if claim is None:
        raise HTTPException(status_code=404, detail="Sinistre introuvable.")
    client = (claim["Code_Client"] or "").strip()
    montant = claim["Montant_Reglement"] or 0
    piece, compte = reglement.num_piece.strip(), reglement.code_banque.strip()
    if not client:
        raise HTTPException(status_code=422, detail="Règlement : le code client du sinistre est obligatoire.")
    if montant <= 0:
        raise HTTPException(status_code=422, detail="Renseignez le montant du règlement.")
    if claim["Code_Type_Branche"] is None:
        raise HTTPException(status_code=422, detail="Règlement : choisissez la branche du sinistre (elle donne le type de la dépense).")
    if compte:
        account = db.execute(text('SELECT TRIM("Type_Dep") AS type_dep FROM dbo."TBanque" WHERE TRIM(code_banque) = :c'), {"c": compte}).mappings().first()
        if account is None:
            raise HTTPException(status_code=422, detail=f"Compte banque {compte} inconnu.")
        # a claim is paid from a compte technique: every règlement in the data is (the frais généraux accounts, D / F, never)
        if (account["type_dep"] or "T").upper() in ("D", "F"):
            raise HTTPException(status_code=422, detail=f"Le compte {compte} est un compte de frais généraux : choisissez un compte technique.")
    sinistre = ((claim["Num_Sinistre_Compagnie_Assure"] or "").strip() or numero.strip())[:20]
    if piece and db.execute(
        text('SELECT 1 FROM dbo."TDepense" WHERE "Typ_dep" = \'T\' AND TRIM(sinistre) = :s AND TRIM(num_cheq) = :p LIMIT 1'), {"s": sinistre, "p": piece}
    ).first():
        raise HTTPException(status_code=409, detail=f"La pièce {piece} est déjà enregistrée comme règlement de ce sinistre.")
    police = db.execute(
        text('SELECT TRIM(num_police) FROM dbo."TPolice" WHERE TRIM(num_int) = TRIM(:i) ORDER BY effet DESC NULLS LAST LIMIT 1'), {"i": claim["Num_Int"] or ""}
    ).scalar() or (claim["Num_Int"] or "").strip() or None
    nom = (claim.get("nom_client") or "").strip() or (db.execute(
        text('SELECT TRIM(nom_client) FROM dbo."TClient" WHERE TRIM(code_client) = :c LIMIT 1'), {"c": client}
    ).scalar() or "")
    # Payments saved at the same time from several PCs get different numbers (lock held until the commit).
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('dbo.TDepense.num_dep'))"))
    num_dep = db.execute(text('SELECT COALESCE(MAX(num_dep), 0) + 1 FROM dbo."TDepense" WHERE "Typ_dep" = :t'), {"t": reglement.typ_dep}).scalar()
    db.execute(
        text(
            'INSERT INTO dbo."TDepense" (num_dep, "Typ_dep", date_dep, mont_dep, objet_dep, code_banque, num_cheq, date_cheq, code_client, '
            'num_police, sinistre, num_quittance, mod_dep, code_type, "Comptabiliser", "Date_Comptabiliser", "Validation", "Montant_RS", "Create_User", "Create_Date") '
            "VALUES (:num, :typ, :date, :montant, :objet, :compte, :piece, :date, :client, :police, :sinistre, '', :mode, :type, :compta, :jour, 'N', 0, :user, now())"
        ),
        {
            "compta": "O" if reglement.comptabiliser else "N", "jour": journal_day(reglement.date_reglement) if reglement.comptabiliser else None,
            "num": num_dep, "typ": reglement.typ_dep, "date": reglement.date_reglement, "montant": montant,
            "objet": (f"SIN{sinistre} : {nom}" if nom else f"SIN{sinistre}")[:50], "compte": compte, "piece": piece, "client": client[:8],
            "police": (police or None) and police[:15], "sinistre": sinistre, "mode": reglement.mod_dep,
            "type": CLAIM_EXPENSE_TYPES.get(int(claim["Code_Type_Branche"]), "T05"), "user": login,
        },
    )
    if reglement.hors_caisse:
        db.execute(text(HORS_CAISSE_DDL))
        db.execute(text(
            'INSERT INTO dbo."TDepenseHorsCaisse" (num_dep, motif, utilisateur, date_saisie) '
            "VALUES (:n, :m, :u, now() AT TIME ZONE 'Africa/Tunis') ON CONFLICT (num_dep) DO UPDATE SET motif = EXCLUDED.motif"
        ), {"n": num_dep, "m": "S" if reglement.regle_siege else "P", "u": login[:50]})
    if reglement.comptabiliser:
        # counted in the feuille de caisse of that day, as a dépense comptabilisée by its validation
        db.execute(text(
            'CREATE TABLE IF NOT EXISTS dbo."TDepenseValide" (num_dep integer PRIMARY KEY, jour date NOT NULL, utilisateur varchar(50), date_saisie timestamp)'
        ))
        db.execute(text(
            'INSERT INTO dbo."TDepenseValide" (num_dep, jour, utilisateur, date_saisie) '
            "VALUES (:n, :j, :u, now() AT TIME ZONE 'Africa/Tunis') ON CONFLICT DO NOTHING"
        ), {"n": num_dep, "j": journal_day(reglement.date_reglement), "u": login[:50]})


@router.post("", status_code=201)
def create_sinistre(payload: dict[str, Any], user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    _ensure_quittance_column(db)
    reglement = _settlement(payload)
    values = _clean_payload(payload)
    if not values.get("Date_Sinistre"):
        raise HTTPException(status_code=422, detail="La date du sinistre est obligatoire.")
    now = datetime.now().replace(microsecond=0)
    login = str(user.get("sub", ""))[:20]
    values.setdefault("Date_Saisie", now)
    values["Date_Saisie"] = values["Date_Saisie"] or now
    values.update({"Date_Systeme": now, "Create_User": login, "Create_Date": now})
    chosen = values.get("Num_Sinistre_Agence")
    try:
        # The table has no unique key: claims saved at the same time from several PCs are numbered one after the
        # other (lock held until the commit), so two of them never get the same year-month-sequence number.
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('dbo.Sinistre.Num_Sinistre_Agence'))"))
        if chosen and db.execute(
            text('SELECT 1 FROM dbo."Sinistre" WHERE TRIM("Num_Sinistre_Agence") = :n'), {"n": str(chosen).strip()}
        ).first():
            raise HTTPException(status_code=409, detail=f"Le sinistre {chosen} existe déjà.")
        check_claim_vehicle(db, values.get("Num_Int"), values.get("Num_Imat"), values["Date_Sinistre"].date())
        values["Num_Sinistre_Agence"] = chosen or _next_number(db, values["Date_Sinistre"].date())
        columns = ", ".join(f'"{key}"' for key in values)
        db.execute(text(f'INSERT INTO dbo."Sinistre" ({columns}) VALUES ({", ".join(f":{key}" for key in values)})'), values)
        if reglement:
            _store_settlement(db, reglement, values["Num_Sinistre_Agence"], login)
        # Like the legacy software, a new file starts its follow-up with the opening step(s) (Etape_Ouverture = 'O').
        for (code,) in db.execute(text('SELECT "Code_Etape" FROM dbo."TEtape_Siniste" WHERE "Etape_Ouverture" = \'O\' ORDER BY 1')).all():
            _insert_follow_up(db, "Sinistre_Suivi", {
                "Num_Sinistre_Agence": values["Num_Sinistre_Agence"], "Code_Etape": code, "Date_Etape": values["Date_Saisie"],
                "Description": "Ouverture de dossier", "Create_User": login, "Create_Date": now,
            })
        db.commit()
        return {"numero": values["Num_Sinistre_Agence"]}
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail=f"Enregistrement impossible : {str(getattr(exc, 'orig', exc))[:250]}") from exc


@router.put("/{numero}")
def update_sinistre(numero: str, payload: dict[str, Any], user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    _ensure_quittance_column(db)
    reglement = _settlement(payload)
    values = _clean_payload(payload)
    values.pop("Num_Sinistre_Agence", None)
    if "Date_Sinistre" in values and not values["Date_Sinistre"]:
        raise HTTPException(status_code=422, detail="La date du sinistre est obligatoire.")
    values.update({"Update_User": str(user.get("sub", ""))[:20], "Update_Date": datetime.now().replace(microsecond=0)})
    assignments = ", ".join(f'"{key}" = :{key}' for key in values)
    try:
        result = db.execute(text(f'UPDATE dbo."Sinistre" SET {assignments} WHERE TRIM("Num_Sinistre_Agence") = :numero_key'), {**values, "numero_key": numero.strip()})
        if result.rowcount == 0:
            db.rollback()
            raise HTTPException(status_code=404, detail="Sinistre introuvable.")
        # Fleet contract: the claim names a vehicle of the fleet covered on its date.
        claim = db.execute(
            text('SELECT "Num_Int", "Num_Imat", "Date_Sinistre" FROM dbo."Sinistre" WHERE TRIM("Num_Sinistre_Agence") = :n'), {"n": numero.strip()}
        ).mappings().first()
        try:
            check_claim_vehicle(db, claim["Num_Int"], claim["Num_Imat"], claim["Date_Sinistre"].date() if claim["Date_Sinistre"] else None)
        except HTTPException:
            db.rollback()
            raise
        if reglement:
            _store_settlement(db, reglement, numero, values["Update_User"])
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail=f"Modification impossible : {str(getattr(exc, 'orig', exc))[:250]}") from exc
    return {"numero": numero.strip()}


@router.delete("/{numero}", status_code=204)
def delete_sinistre(numero: str, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> None:
    """Only the administrator deletes a sinistre (with its suivi). One whose règlement is in the dépenses (TDepense,
    shown in the journal and the feuille de caisse) is not deleted: that dépense is removed first."""
    from app.routers.access import is_admin
    if not is_admin(user):
        raise HTTPException(status_code=403, detail="Seul l’administrateur peut supprimer un sinistre.")
    claim = db.execute(text('SELECT "Num_Sinistre_Compagnie_Assure" FROM dbo."Sinistre" WHERE TRIM("Num_Sinistre_Agence") = :n'), {"n": numero.strip()}).first()
    if claim is None:
        raise HTTPException(status_code=404, detail="Sinistre introuvable.")
    # the règlement is stored under the compagnie's claim number, else the agency's (as _store_settlement)
    sinistre = ((claim[0] or "").strip() or numero.strip())[:20]
    paid = db.execute(text('SELECT COUNT(*) FROM dbo."TDepense" WHERE "Typ_dep" = \'T\' AND TRIM(sinistre) = :s'), {"s": sinistre}).scalar()
    if paid:
        raise HTTPException(status_code=409, detail=f"Ce sinistre a {paid} règlement(s) enregistré(s) dans les dépenses : supprimez d’abord le règlement.")
    try:
        result = db.execute(text('DELETE FROM dbo."Sinistre" WHERE TRIM("Num_Sinistre_Agence") = :n'), {"n": numero.strip()})
        if result.rowcount == 0:
            db.rollback()
            raise HTTPException(status_code=404, detail="Sinistre introuvable.")
        for table in FOLLOW_UP_TABLES:
            db.execute(text(f'DELETE FROM dbo."{table}" WHERE TRIM("Num_Sinistre_Agence") = :n'), {"n": numero.strip()})
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail=f"Suppression impossible : {str(getattr(exc, 'orig', exc))[:250]}") from exc


# ---------------------------------------------------------------------------------------------
# Suivi: the steps of a file (Sinistre_Suivi, steps listed in TEtape_Siniste) and the calls / letters
# sent or received about it (Sinistre_Appel). Rows are keyed by "Cmp", numbered here (the tables have no sequence).
# ---------------------------------------------------------------------------------------------
FOLLOW_UP_TABLES = ("Sinistre_Suivi", "Sinistre_Appel")


class EtapeIn(BaseModel):
    Code_Etape: int
    Date_Etape: datetime | None = None
    Description: str = Field(default="", max_length=200)


class AppelIn(BaseModel):
    Date_Appel: datetime
    Description: str = Field(default="", max_length=200)
    Urgence: str = Field(default="Non Urgent", max_length=50)


def _insert_follow_up(db: Session, table: str, values: dict[str, Any]) -> int:
    # Rows added at the same time from several PCs get different numbers (lock held until the commit).
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"dbo.{table}.Cmp"})
    cmp = db.execute(text(f'SELECT COALESCE(MAX("Cmp"), 0) + 1 FROM dbo."{table}"')).scalar()
    values = {"Cmp": cmp, **values}
    columns = ", ".join(f'"{key}"' for key in values)
    db.execute(text(f'INSERT INTO dbo."{table}" ({columns}) VALUES ({", ".join(f":{key}" for key in values)})'), values)
    return cmp


def _require_claim(db: Session, numero: str) -> str:
    found = db.execute(text('SELECT TRIM("Num_Sinistre_Agence") FROM dbo."Sinistre" WHERE TRIM("Num_Sinistre_Agence") = :n'), {"n": numero.strip()}).scalar()
    if found is None:
        raise HTTPException(status_code=404, detail="Sinistre introuvable.")
    return found


def _require_step(db: Session, code: int) -> None:
    if db.execute(text('SELECT 1 FROM dbo."TEtape_Siniste" WHERE "Code_Etape" = :c'), {"c": code}).first() is None:
        raise HTTPException(status_code=422, detail="Étape inconnue.")


@router.get("/{numero}/suivi")
def get_suivi(numero: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """The file's steps (in date order) and its calls / letters (most recent first)."""
    params = {"n": numero.strip()}
    try:
        etapes = db.execute(
            text(
                'SELECT s."Cmp", s."Code_Etape", TRIM(e."Libelle_Etape") AS "Libelle_Etape", s."Date_Etape", s."Description" '
                'FROM dbo."Sinistre_Suivi" s LEFT JOIN dbo."TEtape_Siniste" e ON e."Code_Etape" = s."Code_Etape" '
                'WHERE TRIM(s."Num_Sinistre_Agence") = :n ORDER BY s."Date_Etape" NULLS LAST, s."Code_Etape", s."Cmp"'
            ),
            params,
        ).mappings().all()
        appels = db.execute(
            text('SELECT "Cmp", "Date_Appel", "Description", "Urgence" FROM dbo."Sinistre_Appel" WHERE TRIM("Num_Sinistre_Agence") = :n ORDER BY "Date_Appel" DESC, "Cmp" DESC'),
            params,
        ).mappings().all()
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Lecture du suivi impossible.") from exc
    return {"etapes": [_plain(row) for row in etapes], "appels": [_plain(row) for row in appels]}


def _write_follow_up(db: Session, action: str, run: Any) -> Any:
    try:
        result = run()
        db.commit()
        return result
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail=f"{action} impossible : {str(getattr(exc, 'orig', exc))[:250]}") from exc


def _update_follow_up(db: Session, table: str, numero: str, cmp: int, values: dict[str, Any]) -> None:
    assignments = ", ".join(f'"{key}" = :{key}' for key in values)
    result = db.execute(
        text(f'UPDATE dbo."{table}" SET {assignments} WHERE "Cmp" = :cmp_key AND TRIM("Num_Sinistre_Agence") = :numero_key'),
        {**values, "cmp_key": cmp, "numero_key": numero.strip()},
    )
    if result.rowcount == 0:
        db.rollback()
        raise HTTPException(status_code=404, detail="Ligne de suivi introuvable.")


def _delete_follow_up(db: Session, table: str, numero: str, cmp: int) -> None:
    result = db.execute(text(f'DELETE FROM dbo."{table}" WHERE "Cmp" = :c AND TRIM("Num_Sinistre_Agence") = :n'), {"c": cmp, "n": numero.strip()})
    if result.rowcount == 0:
        db.rollback()
        raise HTTPException(status_code=404, detail="Ligne de suivi introuvable.")


def _stamp(user: dict[str, Any], kind: str) -> dict[str, Any]:
    return {f"{kind}_User": str(user.get("sub", ""))[:20], f"{kind}_Date": datetime.now().replace(microsecond=0)}


@router.post("/{numero}/etapes", status_code=201)
def add_etape(numero: str, payload: EtapeIn, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, int]:
    claim = _require_claim(db, numero)
    _require_step(db, payload.Code_Etape)
    values = {
        "Num_Sinistre_Agence": claim, "Code_Etape": payload.Code_Etape, "Date_Etape": payload.Date_Etape or datetime.now().replace(microsecond=0),
        "Description": payload.Description.strip(), **_stamp(user, "Create"),
    }
    return {"Cmp": _write_follow_up(db, "Enregistrement", lambda: _insert_follow_up(db, "Sinistre_Suivi", values))}


@router.put("/{numero}/etapes/{cmp}")
def update_etape(numero: str, cmp: int, payload: EtapeIn, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, int]:
    _require_step(db, payload.Code_Etape)
    values = {"Code_Etape": payload.Code_Etape, "Date_Etape": payload.Date_Etape, "Description": payload.Description.strip(), **_stamp(user, "Update")}
    _write_follow_up(db, "Modification", lambda: _update_follow_up(db, "Sinistre_Suivi", numero, cmp, values))
    return {"Cmp": cmp}


@router.delete("/{numero}/etapes/{cmp}", status_code=204)
def delete_etape(numero: str, cmp: int, db: Session = Depends(get_db)) -> None:
    _write_follow_up(db, "Suppression", lambda: _delete_follow_up(db, "Sinistre_Suivi", numero, cmp))


@router.post("/{numero}/appels", status_code=201)
def add_appel(numero: str, payload: AppelIn, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, int]:
    claim = _require_claim(db, numero)
    values = {
        "Num_Sinistre_Agence": claim, "Date_Appel": payload.Date_Appel, "Description": payload.Description.strip(),
        "Urgence": payload.Urgence.strip() or "Non Urgent", **_stamp(user, "Create"),
    }
    return {"Cmp": _write_follow_up(db, "Enregistrement", lambda: _insert_follow_up(db, "Sinistre_Appel", values))}


@router.put("/{numero}/appels/{cmp}")
def update_appel(numero: str, cmp: int, payload: AppelIn, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, int]:
    values = {"Date_Appel": payload.Date_Appel, "Description": payload.Description.strip(), "Urgence": payload.Urgence.strip() or "Non Urgent", **_stamp(user, "Update")}
    _write_follow_up(db, "Modification", lambda: _update_follow_up(db, "Sinistre_Appel", numero, cmp, values))
    return {"Cmp": cmp}


@router.delete("/{numero}/appels/{cmp}", status_code=204)
def delete_appel(numero: str, cmp: int, db: Session = Depends(get_db)) -> None:
    _write_follow_up(db, "Suppression", lambda: _delete_follow_up(db, "Sinistre_Appel", numero, cmp))


# ---------------------------------------------------------------------------------------------
# Reading a scanned constat amiable / déclaration de sinistre (JPG, PNG or PDF)
# ---------------------------------------------------------------------------------------------
_VEHICLE = {
    "nom_assure": "name of the insured (assuré / souscripteur: Nom + Prénom, or the company name)",
    "adresse_assure": "address of the insured",
    "telephone_assure": "phone number of the insured",
    "conducteur": "name of the driver (Nom + Prénom)",
    "adresse_conducteur": "address of the driver",
    "permis": "driving licence number and its date of issue (e.g. '07733323 du 25/01/2013')",
    "compagnie": "insurance company name (e.g. GAT, STAR, COMAR, ASTREE, LLOYD, MAGHREBIA, CARTE, BIAT, AMI, BH, EL AMANA TAKAFUL)",
    "num_police": "policy / contract number, digits exactly as written",
    "agence": "insurance agency (Agence) number or name",
    "attestation": "insurance certificate validity, 'du dd/mm/yyyy au dd/mm/yyyy'",
    "immatriculation": "registration plate exactly as written (e.g. '209 TU 2222', 'RS 209848')",
    "marque": "make and model of the vehicle",
    "trajet": "direction: 'sens suivi', 'venant de' and 'allant à', short",
    "cases": "circumstances boxes ticked for this vehicle (numbers and their printed labels, e.g. '1 en stationnement')",
    "degats": "visible damage / point of impact (dégâts apparents), the damaged parts",
    "observations": "this driver's own observations (box 14), as written",
}
SINISTRE_FIELDS: dict[str, str] = {
    "type_document": "'constat' for a constat amiable d'accident automobile, 'declaration' for a déclaration de sinistre, otherwise 'autre'.",
    "date_sinistre": "Date of the accident or loss, dd/mm/yyyy.",
    "heure_sinistre": "Time of the accident, hh:mm.",
    "lieu_sinistre": "Place of the accident (street, city).",
    "blesses": "'oui' if the document says people were injured (blessés), 'non' if it says no one was, otherwise null.",
    **{f"a_{key}": f"Vehicle A: {hint}." for key, hint in _VEHICLE.items()},
    **{f"b_{key}": f"Vehicle B: {hint}." for key, hint in _VEHICLE.items()},
    "num_sinistre_compagnie": "Claim number given by an insurance company, when printed.",
    "degats_autres": "'oui' / 'non': material damage to other things than vehicles A and B (box 4).",
    "temoins": "Witnesses: names, addresses, phones (box 5), as written.",
    "circonstances": "Short summary of what happened (from the boxes ticked, the sketch and the observations), at most 200 characters.",
}
SINISTRE_PROMPT = (
    "This document is a scanned or photographed Tunisian insurance claim: usually a 'constat amiable d'accident automobile' "
    "(two vehicles A and B) or a 'déclaration de sinistre', in French and/or Arabic. Most values are HANDWRITTEN in the boxes "
    "of a printed form: read the handwriting carefully, box by box, for vehicle A (left, yellow) and vehicle B (right, green). "
    "Fill every requested field that is written on the document. Copy values as written; use null for a box that is empty, "
    "unreadable or not certain, never guess. A déclaration with a single insured goes in the vehicle A fields. "
    "Dates as dd/mm/yyyy, times as hh:mm."
)


def _extract_ai(request: FicheRequest) -> dict[str, Any]:
    if settings.anthropic_api_key:
        client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
        schema = {
            "type": "object",
            "properties": {key: {"type": ["string", "null"], "description": hint} for key, hint in SINISTRE_FIELDS.items()},
            "required": list(SINISTRE_FIELDS),
            "additionalProperties": False,
        }
        response = client.messages.create(
            model=settings.assistant_model,
            max_tokens=8000,
            output_config={"format": {"type": "json_schema", "schema": schema}, "effort": "medium"},
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "document" if request.media_type == "application/pdf" else "image",
                        "source": {"type": "base64", "media_type": request.media_type, "data": request.image_base64},
                    },
                    {"type": "text", "text": SINISTRE_PROMPT},
                ],
            }],
        )
        raw = next((block.text for block in response.content if block.type == "text"), "{}")
        return json.loads(raw)
    schema = {
        "type": "OBJECT",
        "properties": {key: {"type": "STRING", "nullable": True, "description": hint} for key, hint in SINISTRE_FIELDS.items()},
        "required": list(SINISTRE_FIELDS),
    }
    data = _gemini_generate({
        "contents": [{"parts": [{"text": SINISTRE_PROMPT}, {"inline_data": {"mime_type": request.media_type, "data": request.image_base64}}]}],
        "generationConfig": {"response_mime_type": "application/json", "response_schema": schema, "temperature": 0},
    })
    parts = (data.get("candidates") or [{}])[0].get("content", {}).get("parts") or []
    return json.loads("".join(part.get("text", "") for part in parts))


PLATE_RE = re.compile(r"\b(\d{1,4})\s*(TU|RS|تونس)\s*(\d{1,4})\b|\bRS\s*(\d{4,6})\b", re.IGNORECASE)


def _parse_text(raw: str) -> dict[str, Any]:
    """Rule-based reading of OCR text when no AI service is available."""
    flat = re.sub(r"\s+", " ", raw)
    fields: dict[str, Any] = {key: None for key in SINISTRE_FIELDS}
    fields["type_document"] = "constat" if re.search(r"constat", flat, re.IGNORECASE) else "declaration" if re.search(r"d[ée]claration", flat, re.IGNORECASE) else "autre"
    match = re.search(r"\b(\d{1,2})\s*[/.-]\s*(\d{1,2})\s*[/.-]\s*(\d{2,4})\b", flat)
    if match:
        day, month, year = match.groups()
        fields["date_sinistre"] = f"{int(day):02d}/{int(month):02d}/{year if len(year) == 4 else '20' + year}"
    hour = re.search(r"\b([01]?\d|2[0-3])\s*[h:]\s*([0-5]\d)\b", flat)
    if hour:
        fields["heure_sinistre"] = f"{int(hour.group(1)):02d}:{hour.group(2)}"
    place = re.search(r"lieu[^:\n]{0,20}:[ \t]*([^\n]{3,})", raw, re.IGNORECASE)
    if place:
        fields["lieu_sinistre"] = re.split(r"\s{2,}|\t", place.group(1).strip())[0][:50]
    plates = [m.group(0).upper().replace("تونس", "TU") for m in PLATE_RE.finditer(flat)]
    policies = re.findall(r"(?:police|contrat)\s*n?[°o]?\s*[:.]?\s*(\d{6,14})", flat, re.IGNORECASE)
    for side, index in (("a", 0), ("b", 1)):
        if len(plates) > index:
            fields[f"{side}_immatriculation"] = re.sub(r"\s+", " ", plates[index])
        if len(policies) > index:
            fields[f"{side}_num_police"] = policies[index]
    fields["blesses"] = "oui" if re.search(r"bless[ée]s?\s*[:.]?\s*(oui|x)", flat, re.IGNORECASE) else None
    return fields


def _to_iso(value: str | None) -> str | None:
    match = re.match(r"^\s*(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})", value or "")
    if not match:
        return None
    day, month, year = (int(part) for part in match.groups())
    year = year + 2000 if year < 100 else year
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _suggest(db: Session, fields: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None, str]:
    """Extracted fields -> claim columns. The vehicle whose policy is ours is the insured; the other one is the third party."""
    value = lambda key: (fields.get(key) or "").strip() if isinstance(fields.get(key), str) else fields.get(key)  # noqa: E731
    policies = {side: _find_policy(db, value(f"{side}_num_police"), value(f"{side}_immatriculation")) for side in ("a", "b")}
    ours = "b" if policies["b"] and not policies["a"] else "a"
    other = "b" if ours == "a" else "a"
    policy = policies[ours]

    claim_date = _to_iso(value("date_sinistre"))
    hour = value("heure_sinistre")
    suggestion: dict[str, Any] = {
        "Date_Sinistre": f"{claim_date}T{hour}:00" if claim_date and hour and re.fullmatch(r"\d{2}:\d{2}", hour) else claim_date,
        "Lieu_Sinistre": (value("lieu_sinistre") or "")[:50] or None,
        "Num_Int": (re.sub(r"\D", "", value(f"{ours}_num_police") or "") or None),
        "Num_Imat": (value(f"{ours}_immatriculation") or "")[:12] or None,
        "nom_assure": value(f"{ours}_nom_assure") or value(f"{ours}_conducteur"),
        "Degats": (value(f"{ours}_degats") or "")[:50] or None,
        "Code_Compagnie_Assure": _company_code(db, value(f"{ours}_compagnie")),
        "Tiers1": (value(f"{other}_nom_assure") or value(f"{other}_conducteur") or "")[:50] or None,
        "Code_Compagnie_Advers1": _company_code(db, value(f"{other}_compagnie"), "advers"),
        "Num_Int1": (re.sub(r"\D", "", value(f"{other}_num_police") or "") or None),
        "Num_Imat1": (value(f"{other}_immatriculation") or "")[:12] or None,
        "Num_Sinistre_Compagnie_Assure": (value("num_sinistre_compagnie") or "")[:20] or None,
        "Type_Degats": "Corporel" if (value("blesses") or "").lower() == "oui" else "Matériel" if value("type_document") == "constat" else None,
        "Observation": (value("circonstances") or "")[:200] or None,
    }
    if policy:
        suggestion.update({
            "Num_Int": policy["num_int"], "Num_Imat": suggestion["Num_Imat"] or (policy["num_imat"] or None), "Code_Client": policy["code_client"],
            "nom_client": policy["nom_client"], "Code_Compagnie_Assure": policy["code_compagnie"], "code_branche": policy["code_branche"],
            "Code_Type_Branche": policy["code_type_branche"], "Risque": (policy["risque"] or "")[:50] or None,
        })
    return {key: item for key, item in suggestion.items() if item not in (None, "")}, policy, ours.upper()


@router.post("/extract")
def extract_sinistre(request: FicheRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Reads a constat / déclaration (image or PDF) and proposes the claim's values; the user checks them before saving."""
    source = "ai"
    fields: dict[str, Any] | None = None
    if settings.anthropic_api_key or settings.gemini_api_key:
        try:
            fields = _extract_ai(request)
        except (HTTPException, anthropic.APIError, ValueError):
            fields = None  # the AI service is unavailable: fall back on OCR
    if fields is None:
        source = "ocr"
        texts: list[str] = []
        for language, engine in (("fre", 2), ("ara", 1)):
            try:
                value = _ocr_space(request.image_base64, request.media_type, language, engine).strip()
            except Exception:  # noqa: BLE001 - any OCR failure just means "no text from this pass"
                continue
            if value:
                texts.append(value)
        if not texts:
            raise HTTPException(status_code=503, detail="Lecture du document impossible (service OCR indisponible ou texte illisible).")
        fields = _parse_text("\n".join(texts))
    sinistre, policy, side = _suggest(db, fields)
    return {"source": source, "fields": fields, "sinistre": sinistre, "police": policy, "vehicule_assure": side}


class SinistreTextIn(BaseModel):
    text: str = Field(min_length=10, max_length=300_000)


@router.post("/extract-text")
def extract_sinistre_from_text(payload: SinistreTextIn, db: Session = Depends(get_db)) -> dict[str, Any]:
    """The same reading from the text of the constat / déclaration recognised by OCR in the browser (no AI)."""
    fields = _parse_text(payload.text)
    sinistre, policy, side = _suggest(db, fields)
    return {"source": "ocr", "fields": fields, "sinistre": sinistre, "police": policy, "vehicule_assure": side, "infos": label_values(payload.text)}
