
import json
import os
import re
from datetime import date, datetime, timedelta
from typing import Any
from secrets import randbelow

from dotenv import load_dotenv
from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.police_schemas import PoliceWithQuittanceCreate
from app.routers.records_search import STATUT_SQL

load_dotenv()

router = APIRouter(prefix="/api/polices", tags=["Polices"])

DATABASE_URL = os.environ["DATABASE_URL"]

# Reuse the same DB credentials as the application.
# Later this can be replaced with the existing app.database
# session dependency.
engine = create_engine(DATABASE_URL, pool_pre_ping=True)


GARANTIES_DDL = """
    CREATE TABLE IF NOT EXISTS dbo."TPoliceGarantie" (
        num_int character varying(20) PRIMARY KEY,
        vol numeric(14, 3),
        incendie numeric(14, 3),
        bdg numeric(14, 3),
        personnes_transportees numeric(14, 3),
        ind_conducteur numeric(14, 3),
        remarquage numeric(14, 3)
    )
"""


# The garanties ticked under Tous risques / Dommages cumulés with their montants, e.g. {"collision": 50000, "autre": null}.
# A row without garantie: the cover was chosen, nothing ticked under it.
DOMMAGES_DDL = """
    CREATE TABLE IF NOT EXISTS dbo."TPoliceDommages" (
        num_int character varying(20) PRIMARY KEY,
        garanties jsonb NOT NULL
    )
"""
DOMMAGES_UPSERT = (
    'INSERT INTO dbo."TPoliceDommages" (num_int, garanties) VALUES (:num_int, CAST(:garanties AS jsonb)) '
    'ON CONFLICT (num_int) DO UPDATE SET garanties = EXCLUDED.garanties'
)


# « Terme » oui / non of a police (Gestion des polices): TPolice has no column for it, it is kept beside it.
TERME_DDL = """
    CREATE TABLE IF NOT EXISTS dbo."TPoliceTerme" (
        num_int character varying(20) PRIMARY KEY,
        terme character(1) NOT NULL
    )
"""
TERME_UPSERT = (
    'INSERT INTO dbo."TPoliceTerme" (num_int, terme) VALUES (:num_int, :terme) '
    'ON CONFLICT (num_int) DO UPDATE SET terme = EXCLUDED.terme'
)


CARTE_VERTE_DDL = """
    CREATE TABLE IF NOT EXISTS dbo."TQuittanceCarteVerte" (
        num_quittance character varying(15) PRIMARY KEY,
        date_debut date,
        date_fin date
    );
    ALTER TABLE dbo."TQuittanceCarteVerte" ADD COLUMN IF NOT EXISTS periode_consommee character varying(50);
    ALTER TABLE dbo."TQuittanceCarteVerte" ADD COLUMN IF NOT EXISTS solde_echeance character varying(50);
    ALTER TABLE dbo."TQuittanceCarteVerte" ADD COLUMN IF NOT EXISTS observations character varying(200)
"""
CARTE_VERTE_INSERT = (
    'INSERT INTO dbo."TQuittanceCarteVerte" (num_quittance, date_debut, date_fin, periode_consommee, solde_echeance, observations) '
    "VALUES (:n, :du, :au, :periode, :solde, :obs)"
)


def carte_verte_params(number: str, carte: Any) -> dict[str, Any]:
    """The values of a carte verte for CARTE_VERTE_INSERT (empty texts stored as NULL)."""
    clean = lambda value: (value or "").strip() or None  # noqa: E731
    return {"n": number, "du": carte.du, "au": carte.au, "periode": clean(carte.periode_consommee),
            "solde": clean(carte.solde_echeance), "obs": clean(carte.observations)}


REVALORISATION_DDL = """
    CREATE TABLE IF NOT EXISTS dbo."TPoliceRevalorisation" (
        num_int character varying(20) PRIMARY KEY,
        date_revalorisation date,
        date_envoi date
    )
"""
_revalorisation_ready = False


def ensure_revalorisation_table():
    """Revalorisation dates of a policy (the policy table has no column for them); created on first use."""
    global _revalorisation_ready
    if not _revalorisation_ready:
        with engine.begin() as conn:
            conn.execute(text(REVALORISATION_DDL))
        _revalorisation_ready = True


def flag(value):
    if value is None:
        return None
    return "O" if value else "N"


# The code branche of a company has its Nbr_Chiffre_Code characters (GAT 3, BIAT 4, MAGHREBIA 2).
def branch_length(conn, company) -> int | None:
    if company is None:
        return None
    return conn.execute(
        text('SELECT "Nbr_Chiffre_Code" FROM dbo."TCompagnie" WHERE code_compagnie = :c'), {"c": company}
    ).scalar()


# TPolice, TQuittance, TPoliceFlotte and Sinistre keep the code branche in 3 characters, TBranche in 4 (BIAT):
# widened to 4 the first time a 4-character code is stored. Growing a varchar loses nothing and rewrites no data.
BRANCHE_WIDTH_DDL = """
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['TPolice', 'TQuittance', 'TPoliceFlotte', 'Sinistre'] LOOP
        IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'dbo' AND table_name = t
                   AND column_name = 'code_branche' AND character_maximum_length < 4) THEN
            EXECUTE format('ALTER TABLE dbo.%I ALTER COLUMN code_branche TYPE varchar(4)', t);
        END IF;
    END LOOP;
END $$;
"""


# N° police: the year (4 digits), the code branche, then as many digits as wanted; 15 characters at most (the column).
def validate_policy_number(number, branch, length=None):
    if length and len(branch) != length:
        raise HTTPException(
            status_code=422,
            detail=f"Le code branche de cette compagnie contient {length} caractères."
        )
    if not re.fullmatch(r"\d{4}" + re.escape(branch) + r"\d+", number):
        raise HTTPException(
            status_code=422,
            detail="Format attendu : année (4 chiffres) + code branche + chiffres"
        )
    if len(number) > 15:
        raise HTTPException(status_code=422, detail="Le numéro de police contient 15 caractères au maximum.")


@router.post("", status_code=201)
def create_police_with_quittance(
    payload: PoliceWithQuittanceCreate
):
    p = payload.police
    q = payload.quittance
    # a police can be created alone ("Créer la police" of Gestion des polices): its quittance is entered afterwards in
    # Gestion des quittances

    try:
        with engine.begin() as conn:
            # This database has no numbering sequences: numbers are derived from the existing data, under a
            # transaction lock so two simultaneous entries cannot take the same number.
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('dbo.numbering'))"))

            if p.num_police:
                policy_number = p.num_police
            else:
                prefix = f"{datetime.now().year}{p.code_branche}"
                last_policy = conn.execute(
                    text(
                        'SELECT COALESCE(MAX(CAST(RIGHT(TRIM(num_police), 5) AS integer)), 0) '
                        'FROM dbo."TPolice" WHERE TRIM(num_police) ~ :pattern'
                    ),
                    {"pattern": f"^{prefix}[0-9]{{5}}$"},
                ).scalar_one()

                if last_policy >= 99999:
                    raise HTTPException(
                        status_code=409,
                        detail="Séquence des polices épuisée"
                    )

                policy_number = f"{prefix}{last_policy + 1:05d}"

            if p.flotte:
                # a police flotte: its N° is free (typed by the user, or prefix + year + counter), 15 characters at most
                if len(policy_number) > 15:
                    raise HTTPException(status_code=422, detail="Le numéro de police contient 15 caractères au maximum.")
            else:
                validate_policy_number(
                    policy_number, p.code_branche, branch_length(conn, p.code_compagnie)
                )
            if len(p.code_branche) > 3:
                conn.execute(text(BRANCHE_WIDTH_DDL))

            already_used = conn.execute(
                text('SELECT 1 FROM dbo."TPolice" WHERE TRIM(num_police) = :n OR TRIM(num_int) = :n LIMIT 1'),
                {"n": policy_number},
            ).first()
            if already_used:
                raise HTTPException(
                    status_code=409,
                    detail="Ce numéro de police existe déjà."
                )

            # In this database the internal id of a policy is its policy number (column limited to 15 characters).
            internal_id = policy_number

            # Receipt number: today's date (YYYYMMDD) + a 6-digit counter that continues the day's last number.
            day_prefix = f"{datetime.now():%Y%m%d}"
            last_receipt = conn.execute(
                text(
                    'SELECT COALESCE(MAX(CAST(RIGHT(TRIM(num_quittance), 6) AS integer)), 0) '
                    'FROM dbo."TQuittance" WHERE TRIM(num_quittance) ~ :pattern'
                ),
                {"pattern": f"^{day_prefix}[0-9]{{6}}$"},
            ).scalar_one()
            receipt_id = f"{day_prefix}{last_receipt + 1:06d}"
            typed_receipt = (payload.quittance.num_quittance or "").strip() if payload.quittance else ""
            if typed_receipt:
                if conn.execute(text('SELECT 1 FROM dbo."TQuittance" WHERE TRIM(num_quittance) = :n LIMIT 1'), {"n": typed_receipt}).first():
                    raise HTTPException(status_code=409, detail=f"Le numéro de quittance {typed_receipt} existe déjà.")
                receipt_id = typed_receipt

            conn.execute(
                text("""
                    INSERT INTO dbo."TPolice" (
                        num_int, num_police, code_client,
                        code_branche, code_compagnie,
                        effet, "Heure_Effet",
                        expiration, echeance, duree, "Unite",
                        etat, "Date_Mvt", date_creation,
                        "Renouv_An", "Participation",
                        "TousRisque", "HorsTaxe",
                        risque, num_imat, marque,
                        "Serie", "Puissance", "Circulation",
                        "Garantie", "Franchise", capital, neuf, venale,
                        obser, prime_net, commission,
                        prime_total, flotte
                    )
                    VALUES (
                        :num_int, :num_police, :code_client,
                        :code_branche, :code_compagnie,
                        :effet, :heure_effet,
                        :expiration, :echeance, :duree, :unite,
                        :etat, :date_mvt, :date_creation,
                        :renouv_an, :participation,
                        :tous_risque, :hors_taxe,
                        :risque, :num_imat, :marque,
                        :serie, :puissance, :circulation,
                        :garantie, :franchise, :capital, :neuf, :venale,
                        :obser, :prime_net, :commission,
                        :prime_total, :flotte
                    )
                """),
                {
                    "num_int": internal_id,
                    "num_police": policy_number,
                    "code_client": p.code_client,
                    "code_branche": p.code_branche,
                    "code_compagnie": p.code_compagnie,
                    "effet": p.effet,
                    "heure_effet": p.heure_effet,
                    "expiration": p.expiration,
                    "echeance": p.echeance,
                    "duree": p.duree,
                    "unite": p.unite,
                    "etat": p.etat,
                    "date_mvt": p.date_mvt,
                    "date_creation": p.date_creation
                        or datetime.now(),
                    "renouv_an": flag(p.renouvelable),
                    "participation": flag(p.participation),
                    "tous_risque": flag(p.tous_risque),
                    "hors_taxe": flag(p.hors_taxe),
                    "flotte": "O" if p.flotte else "N",
                    "risque": p.risque,
                    "num_imat": p.num_imat,
                    "marque": p.marque,
                    "serie": p.serie,
                    "puissance": p.puissance,
                    "circulation": p.circulation,
                    "garantie": p.garantie,
                    "franchise": p.franchise,
                    "capital": p.capital,
                    "neuf": p.neuf,
                    "venale": p.venale,
                    "obser": p.obser,
                    "prime_net": q.prime_net if q else None,
                    "commission": q.commission if q else None,
                    "prime_total": q.prime_total if q else None,
                }
            )

            if p.terme is not None:
                conn.execute(text(TERME_DDL))
                conn.execute(text(TERME_UPSERT), {"num_int": internal_id, "terme": "O" if p.terme else "N"})

            garanties = payload.garanties.model_dump() if payload.garanties else {}
            if any(value is not None for value in garanties.values()):
                conn.execute(text(GARANTIES_DDL))
                conn.execute(
                    text("""
                        INSERT INTO dbo."TPoliceGarantie"
                            (num_int, vol, incendie, bdg, personnes_transportees, ind_conducteur, remarquage)
                        VALUES
                            (:num_int, :vol, :incendie, :bdg, :personnes_transportees, :ind_conducteur, :remarquage)
                    """),
                    {"num_int": internal_id, **garanties},
                )

            if payload.dommages_cumules is not None:
                conn.execute(text(DOMMAGES_DDL))
                conn.execute(text(DOMMAGES_UPSERT), {"num_int": internal_id, "garanties": json.dumps(payload.dommages_cumules)})

            if payload.revalorisation and payload.revalorisation.date_revalorisation:
                conn.execute(text(REVALORISATION_DDL))
                conn.execute(
                    text('INSERT INTO dbo."TPoliceRevalorisation" (num_int, date_revalorisation, date_envoi) VALUES (:num_int, :d, :e)'),
                    {"num_int": internal_id, "d": payload.revalorisation.date_revalorisation, "e": payload.revalorisation.date_envoi},
                )

            if q is not None:
                conn.execute(
                    text("""
                        INSERT INTO dbo."TQuittance" (
                            num_quittance, num_int,
                            code_client, code_branche,
                            date_saisie, date_emission,
                            echeance, "Periode",
                            prime_net, prime_total,
                            commission, montant_quittance,
                            solde_quittance,
                            "Taxe", timbre,
                            cout_attestation, transport,
                            frais_quit, "Num_Attestation",
                            observation, type_quittance, tc,
                            "TNE", "RE", "AV"
                        )
                        VALUES (
                            :num_quittance, :num_int,
                            :code_client, :code_branche,
                            :date_saisie, :date_emission,
                            :echeance, :periode,
                            :prime_net, :prime_total,
                            :commission, :montant_quittance,
                            :solde_quittance,
                            :taxe, :timbre,
                            :cout_attestation, :transport,
                            :frais_quit, :num_attestation,
                            :observation, :type_quittance, :tc,
                            :tne, :re, :avenant
                        )
                    """),
                    {
                        "num_quittance": receipt_id,
                        "num_int": internal_id,
                        "code_client": p.code_client,
                        "code_branche": p.code_branche,
                        "date_saisie": q.date_saisie
                            or datetime.now(),
                        "date_emission": q.date_emission,
                        # As the legacy data: the first quittance of a police falls due on its date d'effet, au
                        # comptant, a quittance de prime ('P', the type Saisir les pièces de règlement lists).
                        "echeance": q.echeance or p.effet,
                        "periode": (q.periode or "").strip(),  # '' : sans période until validated (Réception comptant)
                        "prime_net": q.prime_net,
                        "prime_total": q.prime_total,
                        "commission": q.commission,
                        "montant_quittance": q.montant_quittance,
                        "solde_quittance": q.solde_quittance,
                        "taxe": q.taxe,
                        "timbre": q.timbre,
                        "cout_attestation": q.cout_attestation,
                        "transport": q.transport,
                        "frais_quit": q.frais_quit,
                        "num_attestation": q.num_attestation,
                        "observation": q.observation,
                        "type_quittance": (q.type_quittance or "").strip() or "P",
                        "tc": "" if (q.type_quittance or "").strip() == "R" else "C",  # a ristourne has no T/C, as in the legacy data
                        "tne": "O" if q.tne else "N",
                        "re": "O" if q.re else "N",
                        "avenant": "O" if q.avenant else "N",
                    }
                )

                # Green card validity ("Carte verte"): from / to dates, kept with the receipt.
                if payload.carte_verte and (payload.carte_verte.du or payload.carte_verte.au):
                    for statement in CARTE_VERTE_DDL.split(";"):
                        conn.execute(text(statement))
                    conn.execute(text(CARTE_VERTE_INSERT), carte_verte_params(receipt_id, payload.carte_verte))

        return {
            "message": "Police et quittance créées" if q is not None else "Police créée",
            "num_int": internal_id,
            "num_police": policy_number,
            "num_quittance": receipt_id if q is not None else None,
        }

    except IntegrityError as exc:
        raise HTTPException(
            status_code=409,
            detail="Identifiant ou numéro de police déjà utilisé"
        ) from exc
    except SQLAlchemyError as exc:
        # Return JSON (not a bare 500) so the browser can show the real database error.
        raise HTTPException(
            status_code=503,
            detail=f"Enregistrement impossible : {str(getattr(exc, 'orig', exc))[:300]}"
        ) from exc

@router.get("/compagnies")
def list_compagnies():
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT
                    code_compagnie,
                    nom_compagnie,
                    "Nbr_Chiffre_Code" AS nbr_chiffre_code
                FROM dbo."TCompagnie"
                ORDER BY nom_compagnie
            """)
        ).mappings().all()

    return [dict(row) for row in rows]

@router.get("/branche")
def get_branche(
    code_compagnie: int = Query(...),
    code_branche: str = Query(...)
):
    code_branche = code_branche.strip().upper()

    with engine.connect() as conn:
        length = branch_length(conn, code_compagnie)
        if not code_branche.isalnum() or (length and len(code_branche) != length):
            raise HTTPException(
                status_code=422,
                detail=f"Le code branche de cette compagnie contient {length or 3} caractères"
            )
        # taux_comm: the commission rate (0.1 = 10 %), commission = prime nette × taux.
        result = conn.execute(
            text("""
                SELECT
                    TRIM(code_branche) AS code_branche,
                    code_compagnie,
                    TRIM(nom_branche) AS nom_branche,
                    taux_comm
                FROM dbo."TBranche"
                WHERE code_compagnie = :compagnie
                  AND TRIM(code_branche) = :branche
                LIMIT 1
            """),
            {
                "compagnie": code_compagnie,
                "branche": code_branche
            }
        ).mappings().first()

    if not result:
        raise HTTPException(
            status_code=404,
            detail="Aucune branche trouvée pour cette compagnie"
        )

    return dict(result)

def _plain(row) -> dict:
    """Row -> JSON-friendly dict with lower-case keys."""
    out = {}
    for key, value in dict(row).items():
        if hasattr(value, "isoformat"):
            value = value.isoformat()
        elif value.__class__.__name__ == "Decimal":
            value = float(value)
        out[key.lower()] = value
    return out


@router.get("/detail")
def get_police_detail(
    num_police: str | None = Query(default=None, max_length=20),
    code_client: str | None = Query(default=None, max_length=20),
    num_imat: str | None = Query(default=None, max_length=20),
    num_int: str | None = Query(default=None, max_length=20),
):
    """Full policy (and its latest receipt) by its internal number (one police of « Visualisation des polices », even
    when another client's police has the same N° police), by policy number, by registration plate (spaces and case ignored: the
    policy in force first, then the latest), or failing that the client's latest policy."""
    number = (num_police or "").strip()
    client = (code_client or "").strip()
    plate = re.sub(r"\s", "", (num_imat or "")).upper()
    internal = (num_int or "").strip()
    if not number and not client and not plate and not internal:
        raise HTTPException(status_code=422, detail="Renseignez un numéro de police, une immatriculation ou un code client")

    with engine.connect() as conn:
        if internal:
            rows = conn.execute(text('SELECT * FROM dbo."TPolice" p WHERE TRIM(p.num_int) = :i'), {"i": internal}).mappings().all()
        elif number:
            rows = conn.execute(
                text('SELECT * FROM dbo."TPolice" p WHERE TRIM(p.num_police) = :n ORDER BY p.date_creation DESC NULLS LAST'),
                {"n": number},
            ).mappings().all()
        elif plate:
            rows = conn.execute(
                text(
                    """SELECT * FROM dbo."TPolice" p WHERE REPLACE(UPPER(TRIM(p.num_imat)), ' ', '') = :i """
                    "ORDER BY (UPPER(TRIM(p.etat)) IN ('AN', 'RV')) DESC, p.effet DESC NULLS LAST, p.date_creation DESC NULLS LAST"
                ),
                {"i": plate},
            ).mappings().all()
            if not rows:
                raise HTTPException(status_code=404, detail="Aucune police pour cette immatriculation")
        else:
            rows = conn.execute(
                text('SELECT * FROM dbo."TPolice" p WHERE TRIM(p.code_client) = :c ORDER BY p.date_creation DESC NULLS LAST, p.num_police DESC'),
                {"c": client},
            ).mappings().all()
        if not rows:
            raise HTTPException(status_code=404, detail="Aucune police trouvée")

        police = _plain(rows[0])
        quittance_rows = conn.execute(
            text('SELECT * FROM dbo."TQuittance" q WHERE q.num_int = :i ORDER BY q.date_emission DESC NULLS LAST, q.num_quittance'),
            {"i": police.get("num_int")},
        ).mappings().all()
        quittance = quittance_rows[0] if quittance_rows else None
        # Its branche: TPolice.code_branche often holds something else than a TBranche code ("015" on MAGHREBIA 001556).
        # So, within the company: the exact code, else its first two characters, else the code the N° police starts with
        # (001556: "00" CHAMEL), else the branche name the risque starts with ("CHAMEL M1 + M5"). None: no branche.
        branche = conn.execute(
            text(
                """
                SELECT COALESCE(
                    (SELECT NULLIF(TRIM(nom_branche), '') FROM dbo."TBranche"
                     WHERE code_compagnie = :cc AND TRIM(code_branche) = TRIM(:cb) LIMIT 1),
                    (SELECT NULLIF(TRIM(nom_branche), '') FROM dbo."TBranche"
                     WHERE code_compagnie = :cc AND LENGTH(TRIM(:cb)) > 2 AND TRIM(code_branche) = LEFT(TRIM(:cb), 2) LIMIT 1),
                    (SELECT NULLIF(TRIM(nom_branche), '') FROM dbo."TBranche"
                     WHERE code_compagnie = :cc AND TRIM(code_branche) <> ''
                       AND LEFT(TRIM(:num), LENGTH(TRIM(code_branche))) = TRIM(code_branche)
                     ORDER BY LENGTH(TRIM(code_branche)) DESC LIMIT 1),
                    (SELECT NULLIF(TRIM(nom_branche), '') FROM dbo."TBranche"
                     WHERE code_compagnie = :cc AND TRIM(nom_branche) <> ''
                       AND LEFT(UPPER(TRIM(:risque)), LENGTH(TRIM(nom_branche))) = UPPER(TRIM(nom_branche))
                     ORDER BY LENGTH(TRIM(nom_branche)) DESC LIMIT 1))
                """
            ),
            {"cc": police.get("code_compagnie"), "cb": police.get("code_branche") or "",
             "num": police.get("num_police") or "", "risque": police.get("risque") or ""},
        ).scalar()

        nom_client = conn.execute(
            text('SELECT nom_client FROM dbo."TClient" WHERE TRIM(code_client) = :c LIMIT 1'),
            {"c": str(police.get("code_client") or "").strip()},
        ).scalar()

        try:
            garanties_row = conn.execute(
                text('SELECT vol, incendie, bdg, personnes_transportees, ind_conducteur, remarquage FROM dbo."TPoliceGarantie" WHERE num_int = :i'),
                {"i": police.get("num_int")},
            ).mappings().first()
        except SQLAlchemyError:
            conn.rollback()  # table not created yet: no guarantees saved so far
            garanties_row = None

        try:
            terme = conn.execute(
                text('SELECT terme FROM dbo."TPoliceTerme" WHERE TRIM(num_int) = :i'),
                {"i": str(police.get("num_int") or "").strip()},
            ).scalar()
        except SQLAlchemyError:
            conn.rollback()  # table not created yet: no terme recorded so far
            terme = None
        police["terme"] = None if terme is None else terme.strip().upper() == "O"

        try:
            revalorisation_row = conn.execute(
                text('SELECT date_revalorisation, date_envoi FROM dbo."TPoliceRevalorisation" WHERE num_int = :i'),
                {"i": str(police.get("num_int") or "").strip()},
            ).mappings().first()
        except SQLAlchemyError:
            conn.rollback()  # table not created yet: no revalorisation saved so far
            revalorisation_row = None

        num_int = str(police.get("num_int") or "").strip()
        try:
            dommages = conn.execute(
                text('SELECT garanties FROM dbo."TPoliceDommages" WHERE TRIM(num_int) = :i'), {"i": num_int},
            ).scalar()
        except SQLAlchemyError:
            conn.rollback()  # table not created yet: none saved so far
            dommages = None

        try:
            signature_row = conn.execute(
                text('SELECT signee, date_rappel FROM dbo."TPoliceSignature" WHERE TRIM(num_int) = :i'), {"i": num_int},
            ).mappings().first()
        except SQLAlchemyError:
            conn.rollback()  # table not created yet
            signature_row = None

    return {
        "dommages_cumules": dommages,
        "signature": _plain(signature_row) if signature_row else None,
        "garanties": _plain(garanties_row) if garanties_row else None,
        "revalorisation": _plain(revalorisation_row) if revalorisation_row else None,
        "nom_client": nom_client,
        "police": police,
        "quittance": _plain(quittance) if quittance else None,
        "quittances": [_plain(row) for row in quittance_rows],
        "nom_branche": branche,
        "matches": len(rows),
    }


@router.get("/client/{code_client}")
def get_client_polices(code_client: str):
    code_client = code_client.strip()

    if not code_client or len(code_client) > 20:
        raise HTTPException(
            status_code=422,
            detail="Code client invalide"
        )

    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT
                    TRIM(p.num_int) AS num_int,
                    TRIM(p.num_police) AS num_police,
                    TRIM(p.code_client) AS code_client,
                    p.code_compagnie,
                    (SELECT TRIM(c.nom_compagnie) FROM dbo."TCompagnie" c WHERE c.code_compagnie = p.code_compagnie) AS nom_compagnie,
                    TRIM(p.code_branche) AS code_branche,
                    TRIM(b.nom_branche) AS nom_branche,
                    TRIM(p.risque) AS risque,
                    p.effet,
                    p.expiration,
                    p.etat,
                    p.prime_net,
                    p.prime_total,
                    p.num_imat,
                    -- a police flotte (as « Polices flotte » lists them): flagged, risque « FLOTTE… », or with vehicles
                    (COALESCE(p.flotte, 'N') = 'O' OR UPPER(COALESCE(p.risque, '')) LIKE '%FLOTTE%'
                     OR EXISTS (SELECT 1 FROM dbo."TPoliceFlotte" f WHERE TRIM(f.num_int) = TRIM(p.num_int))) AS est_flotte
                FROM dbo."TPolice" p

                LEFT JOIN LATERAL (
                    SELECT tb.nom_branche
                    FROM dbo."TBranche" tb
                    WHERE tb.code_compagnie = p.code_compagnie
                      AND TRIM(tb.code_branche) = TRIM(p.code_branche)
                    LIMIT 1
                ) b ON TRUE

                WHERE TRIM(p.code_client) = :code_client

                ORDER BY p.date_creation DESC NULLS LAST,
                         p.num_police DESC
            """),
            {"code_client": code_client}
        ).mappings().all()

    return [dict(row) for row in rows]  

@router.get("")
def list_all_polices():
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT
                    p.num_int,
                    p.num_police,
                    p.code_client,
                    p.code_compagnie,
                    p.code_branche,
                    b.nom_branche,
                    p.effet,
                    p.expiration,
                    p.etat,
                    p.prime_net,
                    p.num_imat
                FROM dbo."TPolice" p
                LEFT JOIN LATERAL (
                    SELECT nom_branche
                    FROM dbo."TBranche" b
                    WHERE b.code_compagnie = p.code_compagnie
                      AND b.code_branche = p.code_branche
                    LIMIT 1
                ) b ON TRUE
                ORDER BY p.date_creation DESC NULLS LAST
                LIMIT 100
            """)
        ).mappings().all()

    return [dict(row) for row in rows]



# N° police typed in Gestion des polices: the polices whose number (or dossier number) contains what is typed, the
# ones starting with it first, the newest first, of the company chosen when there is one; 50 at most.
@router.get("/suggestions")
def police_suggestions(
    q: str = Query(min_length=2, max_length=20),
    code_compagnie: int | None = None,
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, Any]:
    typed = re.sub(r"\s", "", q)
    if len(typed) < 2:
        return {"items": []}
    like = "%" + typed.replace("%", "").replace("_", "") + "%"
    with engine.connect() as conn:
        rows = conn.execute(text(
            """
            SELECT DISTINCT ON (TRIM(p.num_police), TRIM(p.num_int)) TRIM(p.num_police) AS num_police, TRIM(p.num_int) AS num_int,
                   TRIM(p.code_client) AS code_client, TRIM(c.nom_client) AS nom_client, TRIM(k.nom_compagnie) AS nom_compagnie,
                   UPPER(TRIM(p.etat)) AS etat, NULLIF(TRIM(p.num_imat), '') AS num_imat, p.effet,
                   (TRIM(p.num_police) LIKE :prefix OR TRIM(p.num_int) LIKE :prefix) AS starts
            FROM dbo."TPolice" p
            LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(p.code_client)
            LEFT JOIN dbo."TCompagnie" k ON k.code_compagnie = p.code_compagnie
            WHERE (TRIM(p.num_police) LIKE :like OR TRIM(p.num_int) LIKE :like)
              AND (CAST(:c AS integer) IS NULL OR p.code_compagnie = CAST(:c AS integer))
            ORDER BY TRIM(p.num_police), TRIM(p.num_int), p.effet DESC NULLS LAST
            """
        ), {"like": like, "prefix": like[1:], "c": code_compagnie}).mappings().all()
    # the newest numbers first (the year is in the number: 2026 before 2025), then the ones starting with what is typed
    # and the ones in force first (a stable sort keeps the newest first inside each group)
    items = sorted((dict(row) for row in rows), key=lambda row: (row["effet"] is not None, row["effet"] or date.min, row["num_police"] or ""), reverse=True)
    items = sorted(items, key=lambda row: (not row["starts"], row["etat"] not in ("AN", "RV")))[:limit]
    for item in items:
        item.pop("starts", None)
        item["effet"] = item["effet"].isoformat()[:10] if item["effet"] else None
    return {"items": items}


@router.get("/search")
def search_polices(
    numero: str | None = Query(default=None, min_length=4, max_length=50),
    code_client: str | None = Query(default=None, max_length=8),
    code_branche: str | None = Query(default=None, pattern=r"^[0-9]{1,3}$"),
    etat: str | None = Query(default=None, max_length=10),
    num_imat: str | None = Query(default=None, max_length=12),
    effet_du: date | None = None,
    effet_au: date | None = None,
    statut: str | None = Query(default=None, pattern="^(tous|vigueur|susp|expirees)$"),
    revalorisation: str | None = Query(default=None, pattern="^(oui|non)$"),
    page: int | None = Query(default=None, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
):
    conditions = []
    params: dict = {}

    if numero and numero.strip():
        pattern = numero.strip()

        # Accept digits and % only
        if not re.fullmatch(r"[0-9%]+", pattern):
            raise HTTPException(
                status_code=422,
                detail="Utilisez uniquement des chiffres et %"
            )

        # First 4 digits must represent a year
        if not pattern[:4].isdigit():
            raise HTTPException(
                status_code=422,
                detail="Le numéro doit commencer par une année AAAA"
            )

        conditions.append("TRIM(p.num_police) LIKE :pattern")
        params["pattern"] = pattern

    if code_client and code_client.strip():
        conditions.append("TRIM(p.code_client) = :code_client")
        params["code_client"] = code_client.strip()

    if code_branche:
        conditions.append("TRIM(p.code_branche) = :code_branche")
        params["code_branche"] = code_branche.zfill(3)

    if etat and etat.strip():
        conditions.append("UPPER(TRIM(p.etat)) = :etat")
        params["etat"] = etat.strip().upper()

    if num_imat and num_imat.strip():
        conditions.append("UPPER(REPLACE(p.num_imat, ' ', '')) LIKE :num_imat")
        params["num_imat"] = "%" + num_imat.strip().upper().replace(" ", "") + "%"

    if effet_du:
        conditions.append("p.effet >= :effet_du")
        params["effet_du"] = effet_du

    if effet_au:
        conditions.append("p.effet < :effet_au_next")
        params["effet_au_next"] = effet_au + timedelta(days=1)

    # Policies with (oui) or without (non) a revalorisation date.
    ensure_revalorisation_table()
    if revalorisation == "oui":
        conditions.append('EXISTS (SELECT 1 FROM dbo."TPoliceRevalorisation" r WHERE r.num_int = TRIM(p.num_int) AND r.date_revalorisation IS NOT NULL)')
    elif revalorisation == "non":
        conditions.append('NOT EXISTS (SELECT 1 FROM dbo."TPoliceRevalorisation" r WHERE r.num_int = TRIM(p.num_int) AND r.date_revalorisation IS NOT NULL)')

    if not conditions and not statut:
        raise HTTPException(
            status_code=422,
            detail="Renseignez au moins un critère de recherche"
        )

    if statut in STATUT_SQL:
        conditions.append(STATUT_SQL[statut])

    where_sql = " AND ".join("(" + condition + ")" for condition in conditions) or "TRUE"
    # Without `page` the answer is the plain list (max 100); with it, a page of results plus the total.
    limit_sql = "LIMIT 100" if page is None else f"LIMIT {int(page_size)} OFFSET {(int(page) - 1) * int(page_size)}"

    with engine.connect() as conn:
        rows = conn.execute(
            text(f"""
                SELECT
                    p.num_int,
                    p.echeance,
                    p.commission,
                    p.prime_total,
                    p.obser AS observation,
                    p.risque,
                    p.num_police,
                    p.code_client,
                    p.code_compagnie,
                    p.code_branche,
                    b.nom_branche,
                    TRIM(co.nom_compagnie) AS nom_compagnie,
                    p.effet,
                    p.expiration,
                    p.etat,
                    p.prime_net,
                    p.num_imat,
                    rv.date_revalorisation,
                    rv.date_envoi
                FROM dbo."TPolice" p
                LEFT JOIN LATERAL (
                    SELECT tb.nom_branche
                    FROM dbo."TBranche" tb
                    WHERE tb.code_compagnie = p.code_compagnie
                      AND tb.code_branche = p.code_branche
                    LIMIT 1
                ) b ON TRUE
                LEFT JOIN dbo."TPoliceRevalorisation" rv ON rv.num_int = TRIM(p.num_int)
                LEFT JOIN dbo."TCompagnie" co ON co.code_compagnie = p.code_compagnie
                WHERE {where_sql}
                ORDER BY p.effet DESC NULLS LAST, p.num_police, p.num_int
                {limit_sql}
            """),
            params
        ).mappings().all()

        if page is None:
            return [dict(row) for row in rows]

        total = conn.execute(
            text(f'SELECT COUNT(*) FROM dbo."TPolice" p WHERE {where_sql}'),
            params
        ).scalar_one()

    return {"items": [dict(row) for row in rows], "total": total, "page": page, "page_size": page_size}


# The branche written in a N° police, for each company (or the one given): a new number is the year then the code branche
# ("2026" + "011" + digits); the older ones start with the code branche then the year ("011" + "2026" + digits). Only a
# code that exists in TBranche for that company is returned, so nothing is guessed.
NUMBER_BRANCH_SQL = """
WITH c AS (
    SELECT code_compagnie, TRIM(nom_compagnie) AS nom_compagnie, COALESCE(NULLIF(CAST("Nbr_Chiffre_Code" AS int), 0), 3) AS n
    FROM dbo."TCompagnie" WHERE CAST(:compagnie AS int) IS NULL OR code_compagnie = CAST(:compagnie AS int)
), cand AS (
    SELECT c.*, SUBSTRING(CAST(:num AS text) FROM 5 FOR c.n) AS code, 'annee' AS forme
    FROM c WHERE CAST(:num AS text) ~ '^(19|20)[0-9]{2}'
    UNION ALL
    SELECT c.*, LEFT(CAST(:num AS text), c.n), 'ancienne'
    FROM c WHERE SUBSTRING(CAST(:num AS text) FROM c.n + 1 FOR 4) ~ '^(19|20)[0-9]{2}$'
)
SELECT DISTINCT ON (cand.code_compagnie, cand.code)
       cand.code_compagnie, cand.nom_compagnie, cand.code AS code_branche, TRIM(b.nom_branche) AS nom_branche, b.taux_comm, cand.forme
FROM cand JOIN dbo."TBranche" b ON b.code_compagnie = cand.code_compagnie AND TRIM(b.code_branche) = cand.code
WHERE LENGTH(cand.code) = cand.n
ORDER BY cand.code_compagnie, cand.code, cand.forme
"""


# N° of a police flotte, as the legacy software numbers them: the flotte prefix (three identical digits, the GAT flotte
# branches: 999 PNT, 666 PNC, 777 BFPME, 888 CTFCI, and 555), the year, then a 5-digit counter of the prefix and the year
# (555202600045 -> 555202600046).
FLOTTE_PREFIXES = ("555", "666", "777", "888", "999")


@router.get("/numero-flotte")
def next_fleet_number(prefixe: str = Query("555", pattern="^(555|666|777|888|999)$")):
    """The next N° police flotte of the prefix for the current year (Tunis), and the branch the prefix names (if any)."""
    with engine.connect() as conn:
        year = conn.execute(text("SELECT EXTRACT(YEAR FROM (now() AT TIME ZONE 'Africa/Tunis'))::int")).scalar()
        start = f"{prefixe}{year}"
        last = conn.execute(
            text(r"""SELECT MAX(CAST(SUBSTRING(TRIM(num_police) FROM 8) AS integer)) FROM dbo."TPolice"
                     WHERE TRIM(num_police) ~ ('^' || :start || '\d{5}$')"""),
            {"start": start},
        ).scalar() or 0
        branch = conn.execute(
            text('SELECT TRIM(nom_branche) FROM dbo."TBranche" WHERE code_compagnie = 9 AND TRIM(code_branche) = :p LIMIT 1'), {"p": prefixe}
        ).scalar()
    return {"num_police": f"{start}{last + 1:05d}", "prefixe": prefixe, "annee": year, "dernier": last, "nom_branche": branch}


@router.get("/numero-branche")
def number_branch(num_police: str = Query(..., min_length=1, max_length=20), code_compagnie: int | None = None):
    """Companies and branches a N° police can belong to, read from the number itself."""
    number = re.sub(r"[^0-9A-Z]", "", num_police.upper())
    with engine.connect() as conn:
        rows = conn.execute(text(NUMBER_BRANCH_SQL), {"num": number, "compagnie": code_compagnie}).mappings().all()
    return {"candidates": [{**dict(row), "taux_comm": None if row["taux_comm"] is None else float(row["taux_comm"])} for row in rows]}
