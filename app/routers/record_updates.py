import json
import random
import re
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import MetaData, Table, func, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import require_current_user
from app.config import settings
from app.database import get_db
from app.police_schemas import DommagesGarantie, MillimeAmounts
from app.routers.access import is_admin
from app.quittance_a_payer import set_amount


router = APIRouter(prefix="/api", tags=["Modification polices et quittances"], dependencies=[Depends(require_current_user)])


class PoliceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    terme: bool | None = None  # « Terme » oui / non (dbo."TPoliceTerme")

    effet: datetime | None = None
    expiration: datetime | None = None
    echeance: str | None = None
    duree: int | None = None
    unite: str | None = Field(default=None, pattern=r"^[AMJ]$")  # of the durée: A années, M mois, J jours
    etat: str | None = None
    risque: str | None = None
    num_imat: str | None = None
    marque: str | None = None
    garantie: str | None = None
    franchise: int | None = None
    capital: float | None = None
    obser: str | None = None
    prime_net: float | None = None
    commission: float | None = None
    prime_total: float | None = None
    # The other fields of the "Gestion des polices" window (Modifier).
    date_creation: datetime | None = None
    heure_effet: datetime | None = None
    date_mvt: datetime | None = None
    renouvelable: bool | None = None
    participation: bool | None = None
    tous_risque: bool | None = None
    hors_taxe: bool | None = None
    neuf: float | None = None
    venale: float | None = None
    # the garanties ticked under Tous risques / Dommages cumulés and their montants (dbo."TPoliceDommages"); None: no cover
    dommages_cumules: dict[DommagesGarantie, float | None] | None = None


# API field -> TPolice column (mixed case, or an O/N flag).
POLICE_COLUMNS = {"unite": "Unite", "heure_effet": "Heure_Effet", "date_mvt": "Date_Mvt", "renouvelable": "Renouv_An", "participation": "Participation",
                  "tous_risque": "TousRisque", "hors_taxe": "HorsTaxe", "garantie": "Garantie", "franchise": "Franchise"}
POLICE_FLAGS = {"renouvelable", "participation", "tous_risque", "hors_taxe"}


class QuittanceUpdate(MillimeAmounts):
    model_config = ConfigDict(extra="forbid")

    date_saisie: datetime | None = None
    date_emission: datetime | None = None
    echeance: datetime | None = None
    tc: str | None = None
    date_reglement: datetime | None = None
    date_m: datetime | None = None
    periode: str | None = None
    prime_net: float | None = None
    prime_total: float | None = None
    commission: float | None = None
    montant_quittance: float | None = None
    solde_quittance: float | None = None
    taxe: float | None = None
    timbre: float | None = None
    cout_attestation: float | None = None
    observation: str | None = Field(default=None, max_length=50)
    # the other fields of the legacy form « GESTION DES QUITTANCES »
    frais_quit: float | None = None  # Coût de contrat
    transport: float | None = None
    type_quittance: str | None = Field(default=None, pattern="^[PR]$")
    num_attestation: str | None = Field(default=None, max_length=50)
    tne: bool | None = None
    re: bool | None = None
    avenant: bool | None = None
    infoquittance: str | None = Field(default=None, max_length=200)  # Informations supplémentaires
    # the amount asked on the mémoire de règlement instead of the solde (dbo."TQuittanceAPayer"); null: the solde again
    montant_a_payer: float | None = None


# API field -> actual column name where the column is mixed-case.
QUITTANCE_COLUMNS = {"periode": "Periode", "taxe": "Taxe", "date_reglement": "Date_Reglement", "date_m": "Date_M",
                     "num_attestation": "Num_Attestation", "tne": "TNE", "re": "RE", "avenant": "AV"}
QUITTANCE_FLAGS = ("tne", "re", "avenant")  # 'O' / 'N'
QUITTANCE_AMOUNTS = (("prime_net", "La prime nette"), ("frais_quit", "Le coût de contrat"), ("taxe", "La taxe"), ("timbre", "Le timbre"),
                     ("cout_attestation", "Le FSSR"), ("transport", "Le transport"))


def _update_row(db: Session, table_name: str, key_column: str, key_value: str, values: dict[str, Any], column_names: dict[str, str] | None = None) -> None:
    if not values:
        raise HTTPException(status_code=422, detail="Aucune modification fournie.")
    try:
        table = Table(table_name, MetaData(), schema=settings.db_schema, autoload_with=db.get_bind())
        columns = {(column_names or {}).get(field, field): value for field, value in values.items()}
        missing = [name for name in columns if name not in table.c]
        if missing:
            raise HTTPException(status_code=503, detail=f"Colonnes absentes de {settings.db_schema}.{table_name} : {', '.join(missing)}.")
        result = db.execute(update(table).where(func.trim(table.c[key_column]) == key_value.strip()).values(**columns))
        if result.rowcount == 0:
            db.rollback()
            raise HTTPException(status_code=404, detail="Enregistrement introuvable.")
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Impossible d'enregistrer les modifications.") from exc


def _employee_commission_only(db: Session, user: dict[str, Any], table_name: str, key_column: str, key_value: str, values: dict[str, Any],
                              allowed: tuple[str, ...] = ("commission",)) -> None:
    """Only the administrator modifies a policy / receipt; the other users may only correct a commission already set (and,
    on such a receipt, its observation)."""
    if is_admin(user):
        return
    if set(values) - set(allowed):
        raise HTTPException(status_code=403, detail=f"Seul l’administrateur peut modifier ces informations ; vous pouvez seulement corriger : {', '.join(allowed)}.")
    current = db.execute(text(f'SELECT commission FROM dbo."{table_name}" WHERE TRIM({key_column}) = :k LIMIT 1'), {"k": key_value.strip()}).scalar()
    if not current:
        raise HTTPException(status_code=403, detail="Aucune commission à modifier sur cet enregistrement.")


@router.put("/polices/{num_int}")
def update_police(num_int: str, payload: PoliceUpdate, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, str]:
    values = payload.model_dump(exclude_unset=True)
    # every user of « Gestion des polices » may modify a police (user decision 23/12/2026); the quittances keep the rule below
    # « Terme » oui / non: kept in dbo."TPoliceTerme" (TPolice has no column for it)
    if "terme" in values:
        terme = values.pop("terme")
        try:
            from app.routers.polices import TERME_DDL, TERME_UPSERT
            if terme is None:
                if db.execute(text("SELECT to_regclass('dbo.\"TPoliceTerme\"')")).scalar():
                    db.execute(text('DELETE FROM dbo."TPoliceTerme" WHERE TRIM(num_int) = :num_int'), {"num_int": num_int.strip()})
            else:
                db.execute(text(TERME_DDL))
                db.execute(text(TERME_UPSERT), {"num_int": num_int.strip(), "terme": "O" if terme else "N"})
            db.commit()
        except SQLAlchemyError as exc:
            db.rollback()
            raise HTTPException(status_code=503, detail="Impossible d'enregistrer le terme.") from exc
    if "dommages_cumules" in values:
        dommages = values.pop("dommages_cumules")
        try:
            from app.routers.polices import DOMMAGES_DDL, DOMMAGES_UPSERT
            db.execute(text(DOMMAGES_DDL))
            if dommages is None:
                db.execute(text('DELETE FROM dbo."TPoliceDommages" WHERE TRIM(num_int) = :num_int'), {"num_int": num_int.strip()})
            else:
                db.execute(text(DOMMAGES_UPSERT), {"num_int": num_int.strip(), "garanties": json.dumps(dommages)})
            db.commit()
        except SQLAlchemyError as exc:
            db.rollback()
            raise HTTPException(status_code=503, detail="Impossible d'enregistrer les garanties.") from exc
    values = {key: (None if value is None else "O" if value else "N") if key in POLICE_FLAGS else value for key, value in values.items()}
    if values.get("etat"):
        values["etat"] = values["etat"].strip().upper()[:2]
    # Who changed the policy, and when (as the legacy software does).
    values.update({"Update_User": str(user.get("sub") or "")[:20], "Update_Date": datetime.now()})
    _update_row(db, "TPolice", "num_int", num_int.strip(), values, POLICE_COLUMNS)
    return {"num_int": num_int}


@router.put("/quittances/{num_quittance}")
def update_quittance(num_quittance: str, payload: QuittanceUpdate, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, str]:
    values = payload.model_dump(exclude_unset=True)
    # « Montant à payer »: kept apart (not a column of TQuittance), set by every user who sends the mémoires
    has_due = "montant_a_payer" in values
    due = values.pop("montant_a_payer", None)
    if has_due and not values:
        set_amount(db, num_quittance, due, user)
        return {"num_quittance": num_quittance}
    for key, label in (("prime_total", "La prime totale"), ("montant_quittance", "Le montant de la quittance")):
        if key in values and (values[key] is None or values[key] < 0):
            raise HTTPException(status_code=422, detail=f"{label} est obligatoire et ne peut pas être négatif(ve).")
    for key, label in QUITTANCE_AMOUNTS:
        if values.get(key) is not None and values[key] < 0 and not (key == "prime_net" and values.get("type_quittance") == "R"):
            raise HTTPException(status_code=422, detail=f"{label} ne peut pas être négatif(ve).")
    if values.get("periode") and not re.fullmatch(r"(0[1-9]|1[0-2])/[0-9]{4}", values["periode"].strip()):
        raise HTTPException(status_code=422, detail="Débitée le : le mois et l’année (MM/AAAA).")
    if "tc" in values and values["tc"] not in (None, "", "T", "C"):
        raise HTTPException(status_code=422, detail="TC : T (terme) ou C (comptant).")
    _employee_commission_only(db, user, "TQuittance", "num_quittance", num_quittance, values, ("commission", "observation"))
    for key in QUITTANCE_FLAGS:
        if key in values:
            values[key] = "O" if values[key] else "N"
    for key in ("num_attestation", "observation", "infoquittance", "periode"):
        if key in values:
            values[key] = (values[key] or "").strip()
    # a ristourne has no T/C, as in the legacy data (Réception comptant lists it so); a prime keeps or gets one
    if "type_quittance" in values or "tc" in values:
        current = db.execute(text('SELECT TRIM(COALESCE(tc, \'\')) AS tc, TRIM(COALESCE(type_quittance, \'\')) AS type FROM dbo."TQuittance" WHERE TRIM(num_quittance) = :n'),
                             {"n": num_quittance.strip()}).first()
        kind = values.get("type_quittance") or (current.type if current is not None else "")
        if kind == "R":
            values["tc"] = ""
        elif current is not None and not (values.get("tc") if "tc" in values else current.tc):
            raise HTTPException(status_code=422, detail="Choisissez le TC de la prime : T (terme) ou C (comptant).")
    # the solde follows the montant: what is already paid on the quittance stays paid
    if "montant_quittance" in values and "solde_quittance" not in values:
        row = db.execute(text(
            'SELECT COALESCE(montant_quittance, 0) AS montant, COALESCE(solde_quittance, 0) AS solde FROM dbo."TQuittance" WHERE TRIM(num_quittance) = :n FOR UPDATE'
        ), {"n": num_quittance.strip()}).first()
        if row is not None:
            paid = round(float(row.montant) - float(row.solde), 3)
            solde = round(values["montant_quittance"] - paid, 3)
            if solde < 0:
                db.rollback()
                raise HTTPException(status_code=422, detail=f"{paid:.3f} DT sont déjà réglés sur cette quittance : le montant ne peut pas être inférieur.")
            values["solde_quittance"] = solde
    _update_row(db, "TQuittance", "num_quittance", num_quittance, values, QUITTANCE_COLUMNS)
    if has_due:  # after the montant: checked against the solde it leaves
        set_amount(db, num_quittance, due, user)
    return {"num_quittance": num_quittance}


class QuittanceCreate(MillimeAmounts):
    model_config = ConfigDict(extra="forbid")

    num_int: str = Field(min_length=1, max_length=15)
    code_client: str = Field(min_length=1, max_length=8)
    num_quittance: str | None = Field(default=None, max_length=15)
    date_saisie: datetime | None = None
    date_emission: datetime | None = None
    echeance: datetime | None = None
    tc: str | None = Field(default=None, pattern="^[TC]$")
    # MM/YYYY, when it is chosen at the creation
    periode: str | None = Field(default=None, pattern=r"^(0[1-9]|1[0-2])/[0-9]{4}$")
    prime_net: float | None = None
    # the parts of the prime totale (+ frais_quit, taxe) and of the montant (+ timbre, cout_attestation, transport)
    frais_quit: float | None = None
    taxe: float | None = None
    timbre: float | None = None
    cout_attestation: float | None = None
    transport: float | None = None
    prime_total: float | None = None
    commission: float | None = None
    montant_quittance: float | None = None
    solde_quittance: float | None = None
    date_reglement: datetime | None = None
    date_m: datetime | None = None
    # the other fields of the legacy entry form: P prime / R ristourne, N° attestation, T.N.E., RE, avenant ('O' / 'N')
    type_quittance: str = Field(default="P", pattern="^[PR]$")
    num_attestation: str | None = Field(default=None, max_length=50)
    observation: str | None = Field(default=None, max_length=50)
    tne: bool = False
    re: bool = False
    avenant: bool = False
    infoquittance: str | None = Field(default=None, max_length=200)  # Informations supplémentaires
    # « Montant à payer »: asked of the client on the mémoire de règlement instead of the solde (kept apart, TQuittanceAPayer)
    montant_a_payer: float | None = None


@router.post("/quittances", status_code=201)
def create_quittance(payload: QuittanceCreate, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, str]:
    """Enters a receipt for an existing policy of the client (the policy / receipt creation flow is separate)."""
    due = payload.montant_a_payer
    if due is not None and round(due, 3) != 0:
        # checked before the quittance is stored: a refused montant à payer stores nothing
        if due < 0:
            raise HTTPException(status_code=422, detail="Le montant à payer ne peut pas être négatif.")
        solde = payload.solde_quittance if payload.solde_quittance is not None else payload.montant_quittance
        if solde is not None and round(due, 3) > round(solde, 3):
            raise HTTPException(status_code=422, detail=f"Le montant à payer ({due:.3f}) ne peut pas dépasser le solde de la quittance ({solde:.3f}).")
    policy = db.execute(
        text('SELECT TRIM(code_client) AS code_client, TRIM(code_branche) AS code_branche FROM dbo."TPolice" WHERE TRIM(num_int) = :n'),
        {"n": payload.num_int.strip()},
    ).mappings().first()
    if not policy:
        raise HTTPException(status_code=404, detail="Police introuvable.")
    if policy["code_client"] != payload.code_client.strip():
        raise HTTPException(status_code=422, detail="Cette police n'appartient pas à ce client.")

    # Without a typed number: Q + yymmddhhmmss + 2 random digits (15 characters, the column size).
    number = (payload.num_quittance or "").strip() or f"Q{datetime.now():%y%m%d%H%M%S}{random.randint(0, 99):02d}"
    period_source = payload.date_emission or payload.echeance or payload.date_saisie or datetime.now()
    try:
        db.execute(
            text(
                'INSERT INTO dbo."TQuittance" (num_quittance, num_int, code_client, code_branche, date_saisie, date_emission, echeance, '
                'tc, "Periode", prime_net, prime_total, commission, montant_quittance, solde_quittance, "Date_Reglement", "Date_M", observation, type_quittance, '
                'frais_quit, "Taxe", timbre, cout_attestation, transport, "Num_Attestation", "TNE", "RE", "AV", infoquittance) '
                "VALUES (:num_quittance, :num_int, :code_client, :code_branche, :date_saisie, :date_emission, :echeance, "
                ":tc, :periode, :prime_net, :prime_total, :commission, :montant_quittance, :solde_quittance, :date_reglement, :date_m, :observation, :type_quittance, "
                ":frais_quit, :taxe, :timbre, :cout_attestation, :transport, :num_attestation, :tne, :re, :avenant, :infoquittance)"
            ),
            {
                "num_quittance": number, "num_int": payload.num_int.strip(), "code_client": payload.code_client.strip(),
                "code_branche": policy["code_branche"], "date_saisie": payload.date_saisie or datetime.now(),
                "date_emission": payload.date_emission, "echeance": payload.echeance,
                "tc": "" if payload.type_quittance == "R" else payload.tc,  # a ristourne has no T/C, as in the legacy data (Réception comptant lists it so)
                # the période chosen, else: a comptant quittance gets its période when it is validated in Réception comptant: until then it is
                # "sans période" ('') and listed there; a terme one keeps the month of its échéance
                "periode": payload.periode or ("" if payload.tc != "T" else f"{period_source:%m/%Y}"), "prime_net": payload.prime_net,
                "prime_total": payload.prime_total if payload.prime_total is not None else payload.montant_quittance, "commission": payload.commission,
                "montant_quittance": payload.montant_quittance, "solde_quittance": payload.solde_quittance,
                "date_reglement": payload.date_reglement, "date_m": payload.date_m or datetime.now(),
                "frais_quit": payload.frais_quit, "taxe": payload.taxe, "timbre": payload.timbre,
                "cout_attestation": payload.cout_attestation, "transport": payload.transport,
                "observation": (payload.observation or "").strip(), "type_quittance": payload.type_quittance,
                "num_attestation": (payload.num_attestation or "").strip(),
                "tne": "O" if payload.tne else "N", "re": "O" if payload.re else "N", "avenant": "O" if payload.avenant else "N",
                "infoquittance": (payload.infoquittance or "").strip() or None,
            },
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"Le numéro de quittance {number} existe déjà.") from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail=f"Enregistrement impossible : {str(getattr(exc, 'orig', exc))[:250]}") from exc
    if due is not None and round(due, 3) != 0:
        set_amount(db, number, due, user)
    return {"num_quittance": number}


@router.get("/quittances/{num_quittance}/attestations")
def quittance_attestations(num_quittance: str, db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    """The attestations of a quittance (legacy table RQuittance_Attestation, the cancelled ones left out), as the
    « Attestation » list of the legacy form."""
    try:
        rows = db.execute(text(
            'SELECT TRIM("Num_Attestation") AS num_attestation, TRIM("Observation") AS observation, "Date_Attestation" AS date_attestation '
            'FROM dbo."RQuittance_Attestation" WHERE TRIM("Num_Quittance") = :n AND COALESCE(TRIM("Annule"), \'N\') <> \'O\' '
            'ORDER BY "Date_Attestation" DESC NULLS LAST'
        ), {"n": num_quittance.strip()}).mappings().all()
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Attestations indisponibles.") from exc
    return [{**dict(row), "date_attestation": row["date_attestation"].isoformat() if row["date_attestation"] else None} for row in rows]
