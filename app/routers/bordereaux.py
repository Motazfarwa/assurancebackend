"""Bordereaux received from the insurers' head offices (Excel files) and their confrontation with the agency data.

Reception stores the lines of the file; confrontation compares them with what the agency already holds
(policies and receipts) and lists what does not match. Nothing in the policy / receipt tables is modified.
"""
import re
from datetime import date, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import require_current_user
from app.database import get_db


router = APIRouter(prefix="/api/bordereaux", tags=["Bordereaux"], dependencies=[Depends(require_current_user)])

DDL = (
    """
    CREATE TABLE IF NOT EXISTS dbo."TBordereauCie" (
        id_bordereau bigserial PRIMARY KEY,
        code_compagnie integer NOT NULL,
        tc character varying(1) NOT NULL,
        periode character varying(7) NOT NULL,
        date_reception date,
        fichier character varying(200),
        nb_lignes integer NOT NULL DEFAULT 0,
        total_prime numeric(16, 3) NOT NULL DEFAULT 0,
        created_by character varying(60),
        created_at timestamp NOT NULL DEFAULT now(),
        UNIQUE (code_compagnie, tc, periode)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dbo."TBordereauLigne" (
        id_ligne bigserial PRIMARY KEY,
        id_bordereau bigint NOT NULL REFERENCES dbo."TBordereauCie" (id_bordereau) ON DELETE CASCADE,
        ligne integer NOT NULL DEFAULT 0,
        num_police character varying(30) NOT NULL,
        code_client character varying(12),
        nom_client character varying(120),
        echeance date,
        num_quittance character varying(30),
        prime_net numeric(14, 3),
        commission numeric(14, 3),
        prime_total numeric(14, 3)
    )
    """,
    'CREATE INDEX IF NOT EXISTS ix_bordereau_ligne_bordereau ON dbo."TBordereauLigne" (id_bordereau)',
    # Fusion status of the bordereau (set by the "Fusion bordereau" module).
    """
    ALTER TABLE dbo."TBordereauCie"
        ADD COLUMN IF NOT EXISTS fusionne character varying(1) NOT NULL DEFAULT 'N',
        ADD COLUMN IF NOT EXISTS date_fusion timestamp,
        ADD COLUMN IF NOT EXISTS fusion_par character varying(60)
    """,
    # The Total of the bordereau as given by the company (typed at the top, as the legacy): the Solde is that Total less
    # the Prime Total of the lines entered. NULL: the total of the lines (an imported file).
    'ALTER TABLE dbo."TBordereauCie" ADD COLUMN IF NOT EXISTS total_annonce numeric(16, 3)',
)
_tables_ready = False

TOLERANCE = 0.005

def _echeance_month(policy: Any) -> int | None:
    """The month of the police's échéance ("dd/mm"), None when it cannot be read (IsNumeric of the old procedure)."""
    month = str(policy["echeance"] or "")[3:5].strip()
    return int(month) if month.isdigit() else None


def _due_by_months(month: int, duree: int, wanted: int) -> bool:
    """Unite M, as the loop of PS_Imp_Confrontation: from the échéance's month every durée months up to 24, a month
    counting once past 12 (all of them for the durées 1, 2, 3, 4, 6 and 12)."""
    return any(value - 12 == wanted for value in range(month, 25, duree) if value > 12)


def _terme_line_reasons(policy: Any, month: int, divers: bool, receipt_exists: bool) -> list[str]:
    """The observations of the old program on a line of a terme bordereau whose police exists (PS_Imp_Confrontation)."""
    reasons = []
    if divers:
        reasons.append("Police ne concerne pas le code")
    if receipt_exists:
        reasons.append("Quittance terme existe déjà")
    if policy["etat"] == "RE":
        return [*reasons, "Police résiliée"]
    if policy["etat"] == "SS":
        return [*reasons, "Police suspendue"]
    unit, due, duree = (policy["unite"] or "").strip().upper(), _echeance_month(policy), int(policy["duree"] or 0)
    if unit == "A" and due is not None and due != month:
        reasons.append("Échéance police erronée")
    elif unit == "M":
        if due is None:
            reasons.append("Vérifier échéance police")
        elif duree <= 0:  # the old loop never ends on it
            reasons.append("Vérifier durée police")
        elif not _due_by_months(due, duree, month):
            reasons.append("Échéance police erronée")
    return reasons


def _awaited_observation(policy: Any, month: int, year: int) -> str | None:
    """What the old program says of an active police without expiration date that the terme bordereau does not hold
    (PS_Imp_Confrontation); None: no terme awaited for the period. An annual police that took effect in the period's year
    is not awaited (its first quittance is a comptant)."""
    unit, due, duree = (policy["unite"] or "").strip().upper(), _echeance_month(policy), int(policy["duree"] or 0)
    if due is None:
        return "Vérifier échéance police"
    if unit == "M":
        if duree <= 0:
            return "Vérifier durée police"
        return "Terme non parvenu" if _due_by_months(due, duree, month) else None
    if unit == "A" and due == month and policy["effet"] is not None and policy["effet"].year != year:
        return "Terme non parvenu"
    return None


LINE_COLUMNS = "id_ligne, ligne, num_police, code_client, nom_client, echeance, num_quittance, prime_net, commission, prime_total"


class LigneIn(BaseModel):
    num_police: str = Field(min_length=1, max_length=30)
    code_client: str | None = Field(default=None, max_length=12)
    nom_client: str | None = Field(default=None, max_length=120)
    echeance: date | None = None
    num_quittance: str | None = Field(default=None, max_length=30)
    prime_net: float | None = None
    commission: float | None = None
    prime_total: float | None = None


class BordereauIn(BaseModel):
    code_compagnie: int
    tc: Literal["T", "C"] = "T"
    periode: str = Field(pattern=r"^(0[1-9]|1[0-2])/[0-9]{4}$")
    date_reception: date | None = None
    fichier: str | None = Field(default=None, max_length=200)
    total_annonce: float | None = None
    lignes: list[LigneIn] = Field(min_length=1, max_length=20000)


def _ensure_tables(db: Session) -> None:
    global _tables_ready
    if _tables_ready:
        return
    try:
        for statement in DDL:
            db.execute(text(statement))
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail=f"Tables des bordereaux indisponibles : {str(getattr(exc, 'orig', exc))[:200]} (exécutez migrations/004_bordereaux.sql).",
        ) from exc
    _tables_ready = True


def _clean_number(value: Any) -> str:
    """'2320140843.0' / ' 2320140843 ' -> '2320140843'."""
    return re.sub(r"\.0+$", "", str(value or "").strip())


def _plain(row: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in dict(row).items():
        if hasattr(value, "isoformat"):
            value = value.isoformat()
        elif value.__class__.__name__ == "Decimal":
            value = float(value)
        out[key] = value
    return out


def _refresh_totals(db: Session, bordereau_id: int) -> None:
    db.execute(
        text(
            'UPDATE dbo."TBordereauCie" SET '
            'nb_lignes = (SELECT COUNT(*) FROM dbo."TBordereauLigne" WHERE id_bordereau = :i), '
            'total_prime = COALESCE((SELECT SUM(prime_total) FROM dbo."TBordereauLigne" WHERE id_bordereau = :i), 0) '
            "WHERE id_bordereau = :i"
        ),
        {"i": bordereau_id},
    )


def _line_params(line: LigneIn, number: int) -> dict[str, Any]:
    return {
        "ligne": number,
        "num_police": _clean_number(line.num_police),
        "code_client": (line.code_client or "").strip() or None,
        "nom_client": (line.nom_client or "").strip() or None,
        "echeance": line.echeance,
        "num_quittance": _clean_number(line.num_quittance) or None,
        "prime_net": line.prime_net,
        "commission": line.commission,
        "prime_total": line.prime_total,
    }


def _zeroless(number: Any) -> str:
    """'001777' -> '1777': the insurers' Excel files drop the leading zeros of the agency's numbers."""
    return _clean_number(number).lstrip("0")


def _policies_by_number(db: Session, numbers: list[str], select_sql: str) -> dict[str, Any]:
    """Number named by a file -> the agency's policy (num_int), the leading zeros aside ('1777' finds '001777').
    The exact number wins; otherwise the policy must be the only one with that number once the zeros are dropped."""
    wanted = sorted({_clean_number(number) for number in numbers if _clean_number(number)})
    keys = sorted({_zeroless(number) for number in wanted if _zeroless(number)})
    by_key: dict[str, list[Any]] = {}
    for start in range(0, len(keys), 1000):
        statement = text(
            select_sql + "WHERE LTRIM(TRIM(p.num_int), '0') IN :keys ORDER BY TRIM(p.num_int)"
        ).bindparams(bindparam("keys", expanding=True))
        for row in db.execute(statement, {"keys": keys[start:start + 1000]}).mappings().all():
            same = by_key.setdefault(_zeroless(row["num_int"]), [])
            if all(other["num_int"] != row["num_int"] for other in same):
                same.append(row)
    found: dict[str, Any] = {}
    for number in wanted:
        candidates = by_key.get(_zeroless(number), [])
        exact = next((row for row in candidates if row["num_int"] == number), None)
        if exact is not None or len(candidates) == 1:
            found[number] = exact if exact is not None else candidates[0]
    return found


def _fill_echeances(db: Session, rows: list[dict[str, Any]], periode: str) -> list[dict[str, Any]]:
    """A line without échéance (a file without that column, as BH): the day of our police's échéance in the month of the
    période (police échéance 03/12, période 12/2026: 03/12/2026). Left empty when the police is unknown."""
    missing = sorted({str(row.get("num_police") or "").strip() for row in rows if not row.get("echeance")} - {""})
    if not missing or not re.match(r"^\d{2}/\d{4}$", periode or ""):
        return rows
    month, year = int(periode[:2]), int(periode[3:])
    policies = _policies_by_number(db, missing, 'SELECT TRIM(p.num_int) AS num_int, TRIM(p.echeance) AS echeance FROM dbo."TPolice" p ')
    last_day = (date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)).day
    for row in rows:
        if row.get("echeance"):
            continue
        policy = policies.get(_clean_number(row.get("num_police")))
        match = re.match(r"^\s*(\d{1,2})[/-]", str(policy["echeance"] or "")) if policy else None
        if match and 1 <= int(match.group(1)) <= 31:
            row["echeance"] = date(year, month, min(int(match.group(1)), last_day))
    return rows


def _clients_by_policy(db: Session, numbers: list[str]) -> dict[str, dict[str, Any]]:
    """Policy numbers of a file -> the agency's num_int and the client (code and name) of that policy."""
    rows = _policies_by_number(
        db, numbers,
        'SELECT TRIM(p.num_int) AS num_int, TRIM(p.code_client) AS code_client, TRIM(c.nom_client) AS nom_client '
        'FROM dbo."TPolice" p LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(p.code_client) ',
    )
    return {number: {"num_int": row["num_int"], "code_client": row["code_client"], "nom_client": row["nom_client"]} for number, row in rows.items()}


class NumerosIn(BaseModel):
    numeros: list[str] = Field(min_length=1, max_length=20000)


@router.post("/clients")
def bordereau_clients(payload: NumerosIn, db: Session = Depends(get_db)) -> dict[str, dict[str, Any]]:
    """Client (code and name) of each policy named by a bordereau, before it is stored."""
    return _clients_by_policy(db, payload.numeros)


INSERT_LINE = (
    'INSERT INTO dbo."TBordereauLigne" (id_bordereau, ligne, num_police, code_client, nom_client, echeance, num_quittance, prime_net, commission, prime_total) '
    "VALUES (:id_bordereau, :ligne, :num_police, :code_client, :nom_client, :echeance, :num_quittance, :prime_net, :commission, :prime_total)"
)


@router.post("", status_code=201)
def save_bordereau(payload: BordereauIn, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Stores a received bordereau; a bordereau already stored for the same company / type / period is replaced."""
    _ensure_tables(db)
    try:
        # The bordereau replaced: when it was fused, the new one stays fused (its quittances are kept, the new lines'
        # are added, the removed lines' are taken out while still unpaid).
        previous = db.execute(
            text('SELECT id_bordereau, fusionne, date_fusion, fusion_par FROM dbo."TBordereauCie" WHERE code_compagnie = :c AND tc = :t AND periode = :p'),
            {"c": payload.code_compagnie, "t": payload.tc, "p": payload.periode},
        ).mappings().first()
        db.execute(
            text('DELETE FROM dbo."TBordereauCie" WHERE code_compagnie = :c AND tc = :t AND periode = :p'),
            {"c": payload.code_compagnie, "t": payload.tc, "p": payload.periode},
        )
        bordereau_id = db.execute(
            text(
                'INSERT INTO dbo."TBordereauCie" (code_compagnie, tc, periode, date_reception, fichier, created_by, total_annonce) '
                "VALUES (:c, :t, :p, :d, :f, :u, :a) RETURNING id_bordereau"
            ),
            {
                "c": payload.code_compagnie, "t": payload.tc, "p": payload.periode,
                "d": payload.date_reception or date.today(), "f": payload.fichier, "u": str(user.get("sub", ""))[:60],
                "a": payload.total_annonce,
            },
        ).scalar_one()
        rows = [{"id_bordereau": bordereau_id, **_line_params(line, number)} for number, line in enumerate(payload.lignes, start=1)]
        # The police, the client code and the client name are the agency's ones ('1777' of the file is our '001777',
        # the name as written in our client file, not the company's spelling); the file's only when the police is unknown.
        clients = _clients_by_policy(db, [row["num_police"] for row in rows])
        for row in rows:
            client = clients.get(row["num_police"])
            if client:
                row["num_police"] = client["num_int"] or row["num_police"]
                row["code_client"] = client["code_client"] or row["code_client"]
                row["nom_client"] = (client["nom_client"] or "")[:120] or row["nom_client"]
        _fill_echeances(db, rows, payload.periode)
        db.execute(text(INSERT_LINE), rows)
        _refresh_totals(db, bordereau_id)
        counts: dict[str, int] = {}
        if previous and previous["fusionne"] == "O":
            old_tag, new_tag = _fusion_tag(previous["id_bordereau"], 0, "", ""), _fusion_tag(bordereau_id, 0, "", "")
            db.execute(
                text("""UPDATE dbo."TBordereauCie" SET fusionne = 'O', date_fusion = :d, fusion_par = :u WHERE id_bordereau = :i"""),
                {"i": bordereau_id, "d": previous["date_fusion"], "u": previous["fusion_par"]},
            )
            db.execute(text("""UPDATE dbo."TQuittance" SET num_bordcie = :n WHERE bordcie = 'O' AND num_bordcie = :o"""), {"n": new_tag, "o": old_tag})
            kept = sorted({str(row["num_quittance"] or "").strip() for row in rows} - {""})
            db.execute(text(
                """DELETE FROM dbo."TQuittance" q WHERE q.bordcie = 'O' AND q.num_bordcie = :t AND NOT (TRIM(q.num_quittance) = ANY(:kept))
                     AND COALESCE(q.solde_quittance, 0) = COALESCE(q.montant_quittance, 0) AND COALESCE(q."Comptabiliser", 'N') <> 'O'
                     AND NOT EXISTS (SELECT 1 FROM dbo."RDetRegCli" d WHERE TRIM(d."Num_quitance") = TRIM(q.num_quittance))"""
            ), {"t": new_tag, "kept": kept})
            counts = _write_fused_quittances(db, rows, payload.tc, payload.periode, payload.date_reception or date.today(), new_tag, str(user.get("sub", "")))
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail=f"Enregistrement impossible : {str(getattr(exc, 'orig', exc))[:250]}") from exc
    return {"id_bordereau": bordereau_id, "nb_lignes": len(payload.lignes), "fusionne": bool(counts), **counts}


@router.get("")
def list_bordereaux(
    code_compagnie: int | None = None,
    tc: str | None = Query(default=None, pattern="^[TC]$"),
    periode: str | None = Query(default=None, pattern=r"^[0-9]{2}/[0-9]{4}$"),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    _ensure_tables(db)
    conditions = ["TRUE"]
    params: dict[str, Any] = {}
    for column, value in (("code_compagnie", code_compagnie), ("tc", tc), ("periode", periode)):
        if value is not None:
            conditions.append(f"b.{column} = :{column}")
            params[column] = value
    rows = db.execute(
        text(
            'SELECT b.*, c.nom_compagnie FROM dbo."TBordereauCie" b LEFT JOIN dbo."TCompagnie" c ON c.code_compagnie = b.code_compagnie '
            f"WHERE {' AND '.join(conditions)} ORDER BY b.created_at DESC LIMIT 200"
        ),
        params,
    ).mappings().all()
    return [_plain(row) for row in rows]


@router.get("/periodes")
def bordereau_periods(
    code_compagnie: int,
    tc: str = Query(default="T", pattern="^[TC]$"),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    """Periods that really have a bordereau for a company and T/C (dbo."TBordereau", or one imported in
    dbo."TBordereauCie"), most recent first, with their line count and fusion status."""
    _ensure_tables(db)
    rows = db.execute(
        text(
            'SELECT TRIM(b."Periode") AS periode, COUNT(*) AS nb_lignes, '
            "SUM(CASE WHEN UPPER(TRIM(COALESCE(b.\"Fusion\", ''))) = 'O' THEN 1 ELSE 0 END) AS nb_fusionnees "
            f'FROM dbo."TBordereau" b WHERE b."Code_Compagnie" = :c AND b.tc = :t AND TRIM(b."Periode") ~ \'^[0-9]{{2}}/[0-9]{{4}}$\' '
            'GROUP BY TRIM(b."Periode") '
            "UNION ALL "
            "SELECT periode, nb_lignes, CASE WHEN fusionne = 'O' THEN nb_lignes ELSE 0 END "
            'FROM dbo."TBordereauCie" WHERE code_compagnie = :c AND tc = :t'
        ),
        {"c": code_compagnie, "t": tc},
    ).mappings().all()
    # TBordereau wins over TBordereauCie for the same period, as in the confrontation.
    periods: dict[str, dict[str, Any]] = {}
    for row in rows:
        periods.setdefault(row["periode"], {
            "periode": row["periode"], "nb_lignes": int(row["nb_lignes"]),
            "fusionne": int(row["nb_lignes"]) > 0 and int(row["nb_fusionnees"]) == int(row["nb_lignes"]),
        })
    return sorted(periods.values(), key=lambda entry: (entry["periode"][3:], entry["periode"][:2]), reverse=True)


@router.get("/confrontation")
def confrontation(
    code_compagnie: int,
    tc: str = Query(default="T", pattern="^[TC]$"),
    periode: str = Query(pattern=r"^[0-9]{2}/[0-9]{4}$"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Compares the stored bordereau with the agency's policies and receipts for the same company and period.
    The bordereau is the one of dbo."TBordereau" (the agency's bordereaux, as in the legacy software); a bordereau
    only imported in this application (dbo."TBordereauCie", e.g. a comptant one) is used when TBordereau has none."""
    _ensure_tables(db)
    legacy = _legacy_bordereau(db, code_compagnie, tc, periode)
    if legacy:
        header, lines = legacy
    else:
        header = db.execute(
            text(
                'SELECT b.*, c.nom_compagnie FROM dbo."TBordereauCie" b LEFT JOIN dbo."TCompagnie" c ON c.code_compagnie = b.code_compagnie '
                "WHERE b.code_compagnie = :c AND b.tc = :t AND b.periode = :p"
            ),
            {"c": code_compagnie, "t": tc, "p": periode},
        ).mappings().first()
        if not header:
            raise HTTPException(status_code=404, detail="Aucun bordereau reçu pour cette compagnie et cette période. Importez-le d'abord (Réception terme ou Réception comptant).")
        header = {**dict(header), "source": "TBordereauCie"}
        lines = [dict(row) for row in db.execute(
            text(f'SELECT {LINE_COLUMNS} FROM dbo."TBordereauLigne" WHERE id_bordereau = :i ORDER BY ligne'),
            {"i": header["id_bordereau"]},
        ).mappings().all()]
        _fill_echeances(db, lines, periode)

    month, year = int(periode[:2]), int(periode[3:])
    first_day = date(year, month, 1)
    next_first = date(year + (month == 12), month % 12 + 1, 1)

    policy_select = (
        'SELECT TRIM(p.num_int) AS num_int, TRIM(p.num_police) AS num_police, TRIM(p.code_client) AS code_client, c.nom_client, '
        'TRIM(p.echeance) AS echeance, p."Unite" AS unite, p.duree, UPPER(TRIM(p.etat)) AS etat, TRIM(p.code_branche) AS code_branche, '
        "p.code_compagnie, p.effet, p.expiration "
        'FROM dbo."TPolice" p LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(p.code_client) '
    )

    # What the agency expects for the period: policies falling due (terme) or receipts issued in the month (comptant).
    if tc == "T":
        # As the old program: the active policies of the compagnie without an expiration date
        active = db.execute(
            text(
                policy_select
                + "WHERE p.code_compagnie = :c AND UPPER(TRIM(p.etat)) NOT IN ('RE', 'SS') AND p.expiration IS NULL "
                "AND TRIM(p.echeance) <> '' ORDER BY TRIM(p.num_int)"
            ),
            {"c": code_compagnie},
        ).mappings().all()
        expected = [{**row, "observation": observation} for row in active if (observation := _awaited_observation(row, month, year))]
    else:
        expected = db.execute(
            text(
                policy_select
                + 'WHERE p.code_compagnie = :c AND EXISTS (SELECT 1 FROM dbo."TQuittance" q WHERE TRIM(q.num_int) = TRIM(p.num_int) '
                "AND q.tc = 'C' AND q.date_emission >= :first_day AND q.date_emission < :next_first) ORDER BY TRIM(p.num_int)"
            ),
            {"c": code_compagnie, "next_first": next_first, "first_day": first_day},
        ).mappings().all()
    # Everything is matched on the internal number (num_int), which is what the insurers' files carry.

    # The policies named by the bordereau (whatever their company), in chunks to keep the IN list small.
    numbers = sorted({_clean_number(line["num_police"]) for line in lines})
    found = _policies_by_number(db, numbers, policy_select)  # '1777' of the file finds our '001777'

    # Receipts the agency already holds for these policies, to compare amounts.
    quittance_numbers = sorted({_clean_number(line["num_quittance"]) for line in lines if line["num_quittance"]})
    receipts_by_number: dict[str, Any] = {}
    for start in range(0, len(quittance_numbers), 1000):
        chunk = quittance_numbers[start:start + 1000]
        statement = text(
            'SELECT TRIM(num_quittance) AS num_quittance, TRIM(num_int) AS num_int, prime_net, commission, prime_total, COALESCE(frais_quit, 0) AS frais_quit FROM dbo."TQuittance" '
            "WHERE TRIM(num_quittance) IN :numbers AND UPPER(COALESCE(TRIM(type_quittance), '')) <> 'R' AND COALESCE(prime_total, 0) >= 0"
        ).bindparams(bindparam("numbers", expanding=True))
        for row in db.execute(statement, {"numbers": chunk}).mappings().all():
            receipts_by_number[row["num_quittance"]] = row
    receipts_by_policy: dict[str, Any] = {}
    internal_ids = sorted({str(found[number]["num_int"]).strip() for number in numbers if number in found})
    for start in range(0, len(internal_ids), 1000):
        chunk = internal_ids[start:start + 1000]
        statement = text(
            'SELECT TRIM(num_quittance) AS num_quittance, TRIM(num_int) AS num_int, prime_net, commission, prime_total, COALESCE(frais_quit, 0) AS frais_quit FROM dbo."TQuittance" '
            "WHERE TRIM(num_int) IN :ids AND echeance >= :first_day AND echeance < :next_first "
            # only the quittance itself (a prime of the same T/C, that period's first): never a ristourne of the
            # policy falling in the month (type R, or written without T/C)
            "AND UPPER(COALESCE(TRIM(type_quittance), 'P')) <> 'R' AND TRIM(COALESCE(tc, '')) = :tc "
            "AND COALESCE(prime_total, 0) >= 0 "
            "ORDER BY (TRIM(COALESCE(\"Periode\", '')) = :periode) DESC, echeance DESC"
        ).bindparams(bindparam("ids", expanding=True))
        for row in db.execute(statement, {"ids": chunk, "first_day": first_day, "next_first": next_first, "tc": tc, "periode": periode}).mappings().all():
            receipts_by_policy.setdefault(row["num_int"], row)

    # terme: the quittances T the policies already have with an échéance in the period's month
    terme_receipts: dict[str, set[str]] = {}
    divers = ""
    if tc == "T":
        divers = str(db.execute(text('SELECT TRIM("Code_Client_Divers") FROM dbo."TParametre" LIMIT 1')).scalar() or "")
        for start in range(0, len(internal_ids), 1000):
            statement = text(
                'SELECT TRIM(num_int) AS num_int, TRIM(num_quittance) AS num_quittance FROM dbo."TQuittance" '
                "WHERE TRIM(num_int) IN :ids AND echeance >= :first_day AND echeance < :next_first AND TRIM(tc) = 'T'"
            ).bindparams(bindparam("ids", expanding=True))
            for row in db.execute(statement, {"ids": internal_ids[start:start + 1000], "first_day": first_day, "next_first": next_first}).mappings().all():
                terme_receipts.setdefault(row["num_int"], set()).add(_clean_number(row["num_quittance"]))
    fused = header["fusionne"] == "O"

    branch_names = {
        str(row["code_branche"]).strip(): row["nom_branche"]
        for row in db.execute(
            text('SELECT code_branche, nom_branche FROM dbo."TBranche" WHERE code_compagnie = :c'), {"c": code_compagnie}
        ).mappings().all()
    }

    def differs(theirs: Any, ours: Any) -> bool:
        return theirs is not None and ours is not None and abs(float(theirs) - float(ours)) > TOLERANCE

    results = []
    seen: set[str] = set()
    for line in lines:
        number = _clean_number(line["num_police"])
        policy = found.get(number)
        reasons: list[str] = []
        status = "ok"
        if policy is None:
            status = "inconnue"
            reasons.append("Police ne concerne pas le code" if tc == "T" else "Police inconnue chez nous")
        elif tc == "T":
            # The rules of the old program, and no other. Once fused, the quittance the line itself gave is not an anomaly:
            # the état stays the one seen before the fusion.
            existing = terme_receipts.get(policy["num_int"], set())
            if fused and line["num_quittance"]:
                existing = existing - {_clean_number(line["num_quittance"])}
            reasons = _terme_line_reasons(policy, month, bool(divers) and str(line["code_client"] or "").strip() == divers, bool(existing))
        else:
            if policy["code_compagnie"] != code_compagnie:
                status = "ecart"
                reasons.append("Police d'une autre compagnie chez nous")
            if line["code_client"] and str(line["code_client"]).strip() != (policy["code_client"] or ""):
                reasons.append(f"Code client différent (chez nous : {policy['code_client']})")
            if policy["etat"] not in ("AN", "RV"):
                reasons.append(f"Police {policy['etat'] or 'sans état'} chez nous")
            receipt = receipts_by_number.get(_clean_number(line["num_quittance"])) if line["num_quittance"] else None
            receipt = receipt or receipts_by_policy.get(str(policy["num_int"]).strip())
            if receipt:
                # The companies' bordereaux give the net premium WITH the quittance's fees (frais_quit: 5, 10, 20 DT…):
                # it matches when it equals our net premium, or our net premium + those fees.
                fees = float(receipt["frais_quit"] or 0)
                if differs(line["prime_net"], receipt["prime_net"]) and differs(line["prime_net"], float(receipt["prime_net"] or 0) + fees):
                    ours = f"{float(receipt['prime_net']):.3f}" + (f" + frais {fees:.3f}" if fees else "")
                    reasons.append(f"Prime nette différente (bordereau {float(line['prime_net']):.3f} / chez nous {ours})")
                for label, theirs, ours in (
                    ("Commission", line["commission"], receipt["commission"]),
                    ("Prime totale", line["prime_total"], receipt["prime_total"]),
                ):
                    if differs(theirs, ours):
                        reasons.append(f"{label} différente (bordereau {float(theirs):.3f} / chez nous {float(ours):.3f})")
        if tc == "C" and number in seen:
            reasons.append("Police en double dans le bordereau")
        seen.add(number)
        if reasons and status == "ok":
            status = "ecart"
        results.append(_plain({
            **line,
            "num_police": policy["num_int"] if policy else line["num_police"],
            "statut": status,
            "motifs": reasons,
            "nom_client_notre": policy["nom_client"] if policy else None,
            "code_client_notre": policy["code_client"] if policy else None,
            "code_branche": policy["code_branche"] if policy else None,
        }))

    received = set(numbers) | {row["num_int"] for row in found.values()}
    not_received = [_plain({"observation": "Terme non parvenu", **row}) for row in expected if row["num_int"] not in received]

    # Totals per branch code: bordereau side and what the agency expected.
    branches: dict[str, dict[str, Any]] = {}

    def branch_entry(code: str | None) -> dict[str, Any]:
        key = code or "—"
        return branches.setdefault(key, {
            "code_branche": key, "nom_branche": branch_names.get(key, ""),
            "nb_bordereau": 0, "prime_net": 0.0, "commission": 0.0, "prime_total": 0.0,
            "nb_attendues": 0, "nb_non_parvenues": 0,
        })

    for row in expected:
        branch_entry(row["code_branche"])["nb_attendues"] += 1
    for row in not_received:
        branch_entry(row["code_branche"])["nb_non_parvenues"] += 1
    for row in results:
        entry = branch_entry(row["code_branche"])
        entry["nb_bordereau"] += 1
        for key in ("prime_net", "commission", "prime_total"):
            entry[key] += float(row[key] or 0)

    counts = {name: sum(1 for row in results if row["statut"] == name) for name in ("ok", "ecart", "inconnue")}
    summary = {
        "nb_lignes": len(results),
        "nb_ok": counts["ok"],
        "nb_ecarts": counts["ecart"],
        "nb_inconnues": counts["inconnue"],
        "nb_non_parvenus": len(not_received),
        "nb_attendues": len(expected),
        "total_prime_net": sum(float(row["prime_net"] or 0) for row in results),
        "total_commission": sum(float(row["commission"] or 0) for row in results),
        "total_prime_total": sum(float(row["prime_total"] or 0) for row in results),
        "fusion": counts["ecart"] == 0 and counts["inconnue"] == 0 and not not_received,
        "fusionne": header["fusionne"] == "O",
        # lines the fusion cannot write into TQuittance (no N° de quittance in the file)
        "nb_sans_quittance": sum(1 for row in results if not str(row.get("num_quittance") or "").strip()),
    }
    if header.get("id_bordereau") and header["fusionne"] == "O":
        # the quittances this bordereau's fusion wrote into TQuittance (0: fused before they were written)
        summary["nb_quittances_fusion"] = db.execute(
            text("""SELECT COUNT(*) FROM dbo."TQuittance" WHERE bordcie = 'O' AND num_bordcie = :t"""),
            {"t": _fusion_tag(header["id_bordereau"], 0, "", "")},
        ).scalar()
    return {
        "bordereau": _plain(header),
        "resume": summary,
        "lignes": results,
        "non_parvenus": not_received,
        "branches": sorted(branches.values(), key=lambda entry: entry["code_branche"]),
    }


LEGACY_KEY = 'b."Code_Compagnie" = :c AND b.tc = :t AND TRIM(b."Periode") = :p'


def _legacy_bordereau(db: Session, code_compagnie: int, tc: str, periode: str) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """(header, lines) of the bordereau stored in dbo."TBordereau" (one row per quittance), or None when it has none.
    Its lines are given the shape of the imported ones: the policy is the internal number (num_int)."""
    rows = db.execute(
        text(
            'SELECT b."Num_Ligne" AS ligne, TRIM(b.num_int) AS num_police, TRIM(b.code_client) AS code_client, TRIM(c.nom_client) AS nom_client, '
            'b.echeance, TRIM(b.num_quittance) AS num_quittance, b.prime_net, b.commission, b.prime_total, '
            'b."Fusion" AS fusion, b."Date_Bordereau" AS date_bordereau, b."Total_Bordereau" AS total_bordereau, '
            'b."Solde_Bordereau" AS solde_bordereau, b."Update_User" AS update_user, b."Update_Date" AS update_date '
            'FROM dbo."TBordereau" b LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(b.code_client) '
            f'WHERE {LEGACY_KEY} ORDER BY b."Num_Ligne"'
        ),
        {"c": code_compagnie, "t": tc, "p": periode},
    ).mappings().all()
    if not rows:
        return None
    company = db.execute(text('SELECT TRIM(nom_compagnie) FROM dbo."TCompagnie" WHERE code_compagnie = :c'), {"c": code_compagnie}).scalar()
    fused = all((row["fusion"] or "").strip().upper() == "O" for row in rows)
    first = rows[0]
    header = {
        "id_bordereau": None, "source": "TBordereau", "code_compagnie": code_compagnie, "nom_compagnie": company, "tc": tc,
        "periode": periode, "date_reception": first["date_bordereau"], "nb_lignes": len(rows),
        "total_prime": float(first["total_bordereau"] or 0) or sum(float(row["prime_total"] or 0) for row in rows),
        "solde_bordereau": first["solde_bordereau"],
        "fusionne": "O" if fused else "N",
        "nb_lignes_fusionnees": sum(1 for row in rows if (row["fusion"] or "").strip().upper() == "O"),
        "date_fusion": max((row["update_date"] for row in rows if row["update_date"]), default=None) if fused else None,
        "fusion_par": (first["update_user"] or "").strip() or None if fused else None,
    }
    keys = ("ligne", "num_police", "code_client", "nom_client", "echeance", "num_quittance", "prime_net", "commission", "prime_total")
    return header, [{key: row[key] for key in keys} for row in rows]


# ---------------------------------------------------------------------------------------------
# Fusion: the quittances of the bordereau go into TQuittance (as the legacy software), montant = solde = prime totale
# (nothing paid yet), Comptabiliser 'N', with the T/C and the période of the bordereau. A quittance already in
# TQuittance is not written again. Each quittance written is tagged (bordcie 'O', num_bordcie = the bordereau) so the
# fusion can be cancelled: the ones still unpaid are removed.
# ---------------------------------------------------------------------------------------------
INSERT_FUSED_QUITTANCE = """
INSERT INTO dbo."TQuittance" (num_quittance, date_saisie, date_emission, num_int, echeance, tc, "Periode", code_client,
    prime_net, montant_quittance, solde_quittance, prime_total, commission, type_quittance, "Comptabiliser", timbre,
    "Create_User", "Create_Date", bordcie, num_bordcie, observation)
VALUES (:num, now(), :emission, :num_int, :echeance, :tc, :periode, :code_client,
    :prime_net, :total, :total, :total, :commission, :type, 'N', 0,
    :user, now(), 'O', :tag, '...')
"""

USED_FUSED_QUITTANCES = """
SELECT TRIM(q.num_quittance) FROM dbo."TQuittance" q
WHERE q.bordcie = 'O' AND q.num_bordcie = :t
  AND (COALESCE(q.solde_quittance, 0) <> COALESCE(q.montant_quittance, 0) OR COALESCE(q."Comptabiliser", 'N') = 'O'
       OR EXISTS (SELECT 1 FROM dbo."RDetRegCli" d WHERE TRIM(d."Num_quitance") = TRIM(q.num_quittance)))
"""


def _fusion_tag(bordereau_id: int | None, code_compagnie: int, tc: str, periode: str) -> str:
    return f"CIE{bordereau_id}" if bordereau_id else f"{code_compagnie}/{tc}/{periode}"[:20]


def _write_fused_quittances(db: Session, lines: list[Any], tc: str, periode: str, emission: Any, tag: str, user: str) -> dict[str, int]:
    """Writes the bordereau's quittances that TQuittance does not have yet; returns the counts."""
    numbers = sorted({str(line["num_quittance"] or "").strip() for line in lines} - {""})
    existing: set[str] = set()
    if numbers:
        existing = {
            row[0] for row in db.execute(
                text('SELECT TRIM(num_quittance) FROM dbo."TQuittance" WHERE TRIM(num_quittance) = ANY(:n)'), {"n": numbers}
            )
        }
    # The police as we know it ('1777' of the file is our '001777'): its num_int, client and company link the quittance
    # to the client and the compagnie in the état des impayés.
    policies = _policies_by_number(
        db, [str(line["num_police"] or "") for line in lines],
        'SELECT TRIM(p.num_int) AS num_int, TRIM(p.code_client) AS code_client FROM dbo."TPolice" p ',
    )
    written, without_number = 0, 0
    for line in lines:
        number = str(line["num_quittance"] or "").strip()
        if not number:
            without_number += 1
            continue
        if number in existing:
            continue
        policy = policies.get(_clean_number(line["num_police"]))
        num_int = policy["num_int"] if policy else _clean_number(line["num_police"])
        code_client = (policy["code_client"] if policy else "") or str(line["code_client"] or "").strip()
        total = float(line["prime_total"] or 0)
        db.execute(text(INSERT_FUSED_QUITTANCE), {
            "num": number[:15], "emission": emission, "num_int": num_int[:15] or None, "echeance": line["echeance"],
            "tc": tc, "periode": periode, "code_client": code_client[:8] if code_client else None,
            "prime_net": float(line["prime_net"] or 0), "total": total, "commission": float(line["commission"] or 0),
            "type": "R" if total < 0 else "P", "user": user[:20], "tag": tag,
        })
        existing.add(number)
        written += 1
    return {"quittances_creees": written, "quittances_existantes": len(lines) - written - without_number, "lignes_sans_quittance": without_number}


def _remove_fused_quittances(db: Session, tag: str) -> None:
    """Removes the quittances written by the fusion; refused when one of them was paid or comptabilisée since."""
    used = db.execute(text(USED_FUSED_QUITTANCES), {"t": tag}).scalars().all()
    if used:
        raise HTTPException(
            status_code=409,
            detail=f"Fusion non annulable : {len(used)} quittance(s) déjà réglée(s) ou comptabilisée(s) ({', '.join(used[:5])}).",
        )
    db.execute(text("""DELETE FROM dbo."TQuittance" WHERE bordcie = 'O' AND num_bordcie = :t"""), {"t": tag})


class PeriodFusionIn(BaseModel):
    code_compagnie: int
    tc: str = Field(default="T", pattern="^[TC]$")
    periode: str = Field(pattern=r"^[0-9]{2}/[0-9]{4}$")
    forcer: bool = False  # merge even though the confrontation found differences (the user confirmed them)


@router.post("/fusion-periode")
def fuse_period(payload: PeriodFusionIn, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Fuses the bordereau of dbo."TBordereau" for a company, T/C and period: its lines are marked "Fusion" = 'O'
    (as the legacy software did); the agency's policies and quittances are not changed."""
    if not _legacy_bordereau(db, payload.code_compagnie, payload.tc, payload.periode):
        raise HTTPException(status_code=404, detail="Aucun bordereau dans TBordereau pour cette compagnie et cette période.")
    result = confrontation(code_compagnie=payload.code_compagnie, tc=payload.tc, periode=payload.periode, db=db)
    summary = result["resume"]
    if summary["fusionne"]:
        raise HTTPException(status_code=409, detail="Ce bordereau est déjà fusionné.")
    if not summary["fusion"] and not payload.forcer:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{summary['nb_ecarts']} écart(s), {summary['nb_inconnues']} police(s) inconnue(s), "
                f"{summary['nb_non_parvenus']} terme(s) non parvenu(s) : consultez la confrontation ou confirmez la fusion."
            ),
        )
    header, lines = _legacy_bordereau(db, payload.code_compagnie, payload.tc, payload.periode)
    counts = _write_fused_quittances(
        db, lines, payload.tc, payload.periode, header["date_reception"],
        _fusion_tag(None, payload.code_compagnie, payload.tc, payload.periode), str(user.get("sub", "")),
    )
    db.execute(
        text(f'UPDATE dbo."TBordereau" b SET "Fusion" = \'O\', "Update_User" = :u, "Update_Date" = now() WHERE {LEGACY_KEY}'),
        {"c": payload.code_compagnie, "t": payload.tc, "p": payload.periode, "u": str(user.get("sub", ""))[:50]},
    )
    db.commit()
    return {**summary, **counts, "fusionne": True}


@router.delete("/fusion-periode", status_code=204)
def cancel_period_fusion(
    code_compagnie: int,
    tc: str = Query(default="T", pattern="^[TC]$"),
    periode: str = Query(pattern=r"^[0-9]{2}/[0-9]{4}$"),
    user: dict[str, Any] = Depends(require_current_user),
    db: Session = Depends(get_db),
) -> None:
    """Cancels the fusion of the bordereau of dbo."TBordereau": its lines go back to "Fusion" = 'N' and the quittances
    the fusion wrote (still unpaid) are removed."""
    _remove_fused_quittances(db, _fusion_tag(None, code_compagnie, tc, periode))
    db.execute(
        text(f'UPDATE dbo."TBordereau" b SET "Fusion" = \'N\', "Update_User" = :u, "Update_Date" = now() WHERE {LEGACY_KEY}'),
        {"c": code_compagnie, "t": tc, "p": periode, "u": str(user.get("sub", ""))[:50]},
    )
    db.commit()


# The T/C of a quittance for Réception comptant, as the legacy screen. A ristourne has no T/C ('') in the legacy data and is
# received au comptant: the ones saved with TC 'C' (2023-2024) are not listed there, so they are of no T/C here ('-').
# A prime saved without T/C (by this application) is a comptant one.
COMPTANT_SQL = (
    "CASE WHEN UPPER(COALESCE(TRIM(type_quittance), '')) = 'R' THEN CASE WHEN COALESCE(TRIM(tc), '') = '' THEN 'C' ELSE '-' END "
    "ELSE COALESCE(NULLIF(TRIM(tc), ''), 'C') END"
)


@router.get("/quittances")
def quittances(
    tc: str = Query(default="C", pattern="^[TC]$"),
    periode: str = Query(default="", pattern=r"^([0-9]{2}/[0-9]{4})?$"),
    annee: int | None = Query(default=None, ge=1900, le=2100),
    code_compagnie: int | None = None,
    compagnies: str | None = Query(default=None, pattern=r"^[0-9]+(,[0-9]+)*$"),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    """Quittances of dbo."TQuittance" of a type (T/C) and period, in the shape of the bordereau lines; an empty period
    gives the quittances whose "Periode" is '' (optionally of one due year). The company is the one of the quittance's
    policy: one company, or a list of them ("1,4,9")."""
    # a "Periode" left NULL is "sans période" as well as ''
    conditions = [
        f"{COMPTANT_SQL} = :t",  # tc and type_quittance are columns of TQuittance only
        "COALESCE(TRIM(q.\"Periode\"), '') = :p",
        # the primes and the ristournes only, as the legacy état « Quittances non débitées » (PS_Imp_Quittance_Non_Debitee,
        # printed by type): a quittance of type C is never among them
        "COALESCE(NULLIF(UPPER(TRIM(q.type_quittance)), ''), 'P') IN ('P', 'R')",
    ]
    params: dict[str, Any] = {"t": tc, "p": periode}
    if annee is not None and not periode:
        conditions.append("EXTRACT(YEAR FROM q.echeance) = :a")
        params["a"] = annee
    if code_compagnie is not None:
        conditions.append("p.code_compagnie = :c")
        params["c"] = code_compagnie
    elif compagnies:
        conditions.append("p.code_compagnie IN :cs")
        params["cs"] = [int(code) for code in compagnies.split(",")]
    statement = text(
        'SELECT TRIM(q.num_int) AS num_police, TRIM(q.code_client) AS code_client, TRIM(c.nom_client) AS nom_client, q.echeance, '
        'TRIM(q.num_quittance) AS num_quittance, ROUND((COALESCE(q.prime_net, 0) + COALESCE(q.frais_quit, 0))::numeric, 3) AS prime_net, '
        # ristourne: a quittance of type R (the filter Prime / Ristourne / Tous of Réception comptant)
        "q.commission, q.prime_total, q.solde_quittance, TRIM(COALESCE(q.type_quittance, '')) = 'R' AS ristourne "
        'FROM dbo."TQuittance" q LEFT JOIN dbo."TPolice" p ON TRIM(p.num_int) = TRIM(q.num_int) '
        'LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(q.code_client) '
        f"WHERE {' AND '.join(conditions)} ORDER BY q.date_emission, q.echeance, TRIM(q.num_quittance) LIMIT 5000"
    )
    if "cs" in params:
        statement = statement.bindparams(bindparam("cs", expanding=True))
    rows = db.execute(statement, params).mappings().all()
    return [_plain(row) for row in rows]


class QuittancePeriodIn(BaseModel):
    num_quittance: str = Field(min_length=1, max_length=15)
    num_int: str = Field(min_length=1, max_length=20)
    periode: str = Field(pattern=r"^([0-9]{2}/[0-9]{4})?$")  # '' takes the validation back
    avant: str = Field(default="", pattern=r"^([0-9]{2}/[0-9]{4})?$")  # the period the quittance has now


@router.put("/quittances/periode")
def set_quittance_period(payload: QuittancePeriodIn, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Validates a comptant quittance of the reception in a period: its "Periode" goes from '' to the month chosen
    (or back to '' when the validation is taken back). Refused when the quittance no longer has the period expected."""
    result = db.execute(
        text(
            'UPDATE dbo."TQuittance" SET "Periode" = :p, "Update_User" = :u, "Update_Date" = now() '
            'WHERE TRIM(num_quittance) = :q AND TRIM(num_int) = :n AND TRIM(COALESCE("Periode", \'\')) = :avant '
            f"AND {COMPTANT_SQL} = 'C'"
        ),
        {"p": payload.periode, "u": str(user.get("sub", ""))[:20], "q": payload.num_quittance.strip(), "n": payload.num_int.strip(), "avant": payload.avant},
    )
    if result.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"La quittance N° {payload.num_quittance} n'a plus la période attendue : rechargez la liste.")
    db.commit()
    return {"num_quittance": payload.num_quittance.strip(), "periode": payload.periode}


class QuittanceLineIn(BaseModel):
    num_quittance: str = Field(min_length=1, max_length=15)  # the number it has now
    num_int: str = Field(min_length=1, max_length=20)
    nouveau_numero: str | None = Field(default=None, min_length=1, max_length=15)
    prime_total: float | None = Field(default=None, ge=0)


# Tables naming a quittance once it is paid, en instance or spent on: its number can no longer change.
QUITTANCE_USES = (
    ("RDetRegCli", "Num_quitance", "un règlement"), ("RPiece", "Num_Quittance", "une pièce"),
    ("TDepense", "num_quittance", "une dépense"), ("TEncaissementValide", "Num_quitance", "un journal validé"),
)


@router.put("/quittances/ligne")
def update_quittance_line(payload: QuittanceLineIn, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Réception comptant: corrects the number or the Prime Total of a comptant quittance of dbo."TQuittance".
    A new Prime Total is also its montant, and moves its solde by the same difference (what was paid stays paid).
    The number changes only while nothing names the quittance (règlement, pièce, dépense) and no other quittance has it."""
    old = payload.num_quittance.strip()
    params = {"q": old, "n": payload.num_int.strip(), "u": str(user.get("sub", ""))[:20]}
    numero = old
    try:
        quittance = db.execute(
            text('SELECT COALESCE(montant_quittance, prime_total, 0) AS montant, COALESCE(solde_quittance, 0) AS solde '
                 f'FROM dbo."TQuittance" WHERE TRIM(num_quittance) = :q AND TRIM(num_int) = :n AND {COMPTANT_SQL} = \'C\' FOR UPDATE'),
            params,
        ).mappings().first()
        if quittance is None:
            raise HTTPException(status_code=404, detail=f"Quittance comptant N° {old} introuvable : rechargez la liste.")
        if payload.prime_total is not None:
            prime = round(payload.prime_total, 3)
            solde = round(float(quittance["solde"]) + prime - float(quittance["montant"]), 3)
            if solde < -0.0005:
                paid = float(quittance["montant"]) - float(quittance["solde"])
                raise HTTPException(status_code=422, detail=f"Prime trop basse : la quittance N° {old} est déjà réglée de {paid:.3f}.")
            db.execute(
                text('UPDATE dbo."TQuittance" SET prime_total = :p, montant_quittance = :p, solde_quittance = :s, "Update_User" = :u, "Update_Date" = now() '
                     f'WHERE TRIM(num_quittance) = :q AND TRIM(num_int) = :n AND {COMPTANT_SQL} = \'C\''),
                {**params, "p": prime, "s": max(solde, 0.0)},
            )
        new = (payload.nouveau_numero or "").strip()
        if new and new != old:
            if db.execute(text('SELECT 1 FROM dbo."TQuittance" WHERE TRIM(num_quittance) = :x LIMIT 1'), {"x": new}).first():
                raise HTTPException(status_code=409, detail=f"Le N° de quittance {new} existe déjà.")
            for table, column, label in QUITTANCE_USES:
                if db.execute(text(f'SELECT 1 FROM dbo."{table}" WHERE TRIM("{column}") = :q LIMIT 1'), params).first():
                    raise HTTPException(status_code=409, detail=f"La quittance N° {old} est déjà utilisée par {label} : son numéro ne peut plus changer.")
            db.execute(
                text('UPDATE dbo."TQuittance" SET num_quittance = :x, "Update_User" = :u, "Update_Date" = now() '
                     f'WHERE TRIM(num_quittance) = :q AND TRIM(num_int) = :n AND {COMPTANT_SQL} = \'C\''),
                {**params, "x": new},
            )
            # its carte verte dates (table of this application, when present) follow the number
            if db.execute(text("SELECT to_regclass('dbo.\"TQuittanceCarteVerte\"')")).scalar():
                db.execute(text('UPDATE dbo."TQuittanceCarteVerte" SET num_quittance = :x WHERE TRIM(num_quittance) = :q'), {**params, "x": new})
            numero = new
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail=f"Modification impossible : {str(getattr(exc, 'orig', exc))[:200]}") from exc
    row = db.execute(
        text('SELECT TRIM(num_quittance) AS num_quittance, prime_total, solde_quittance FROM dbo."TQuittance" WHERE TRIM(num_quittance) = :x AND TRIM(num_int) = :n'),
        {"x": numero, "n": params["n"]},
    ).mappings().first()
    return _plain(row)


@router.get("/{bordereau_id}")
def get_bordereau(bordereau_id: int, db: Session = Depends(get_db)) -> dict[str, Any]:
    _ensure_tables(db)
    header = db.execute(
        text('SELECT b.*, c.nom_compagnie FROM dbo."TBordereauCie" b LEFT JOIN dbo."TCompagnie" c ON c.code_compagnie = b.code_compagnie WHERE b.id_bordereau = :i'),
        {"i": bordereau_id},
    ).mappings().first()
    if not header:
        raise HTTPException(status_code=404, detail="Bordereau introuvable.")
    lines = db.execute(
        text(f'SELECT {LINE_COLUMNS} FROM dbo."TBordereauLigne" WHERE id_bordereau = :i ORDER BY ligne'), {"i": bordereau_id}
    ).mappings().all()
    # a bordereau stored without échéances (before they were taken from the police): shown with the police's
    return {"bordereau": _plain(header), "lignes": [_plain(line) for line in _fill_echeances(db, [dict(line) for line in lines], header["periode"])]}


@router.delete("/{bordereau_id}", status_code=204)
def delete_bordereau(bordereau_id: int, db: Session = Depends(get_db)) -> None:
    _ensure_tables(db)
    # a fused bordereau: its quittances go with it (refused when one is paid or comptabilisée since), as « Annuler la fusion »
    if db.execute(text('SELECT fusionne FROM dbo."TBordereauCie" WHERE id_bordereau = :i'), {"i": bordereau_id}).scalar() == "O":
        _remove_fused_quittances(db, _fusion_tag(bordereau_id, 0, "", ""))
    db.execute(text('DELETE FROM dbo."TBordereauCie" WHERE id_bordereau = :i'), {"i": bordereau_id})
    db.commit()


class FusionIn(BaseModel):
    # Merge even though the confrontation found differences (the user confirmed them).
    forcer: bool = False


@router.post("/{bordereau_id}/fusion")
def fuse_bordereau(
    bordereau_id: int,
    payload: FusionIn,
    user: dict[str, Any] = Depends(require_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Marks a bordereau as merged ("fusionné") once it has been confronted with the agency data."""
    _ensure_tables(db)
    header = db.execute(
        text('SELECT code_compagnie, tc, periode, fusionne, date_reception FROM dbo."TBordereauCie" WHERE id_bordereau = :i'), {"i": bordereau_id}
    ).mappings().first()
    if not header:
        raise HTTPException(status_code=404, detail="Bordereau introuvable.")
    if header["fusionne"] == "O":
        raise HTTPException(status_code=409, detail="Ce bordereau est déjà fusionné.")
    result = confrontation(code_compagnie=header["code_compagnie"], tc=header["tc"], periode=header["periode"], db=db)
    summary = result["resume"]
    if not summary["fusion"] and not payload.forcer:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{summary['nb_ecarts']} écart(s), {summary['nb_inconnues']} police(s) inconnue(s), "
                f"{summary['nb_non_parvenus']} terme(s) non parvenu(s) : consultez la confrontation ou confirmez la fusion."
            ),
        )
    lines = _fill_echeances(db, [dict(line) for line in db.execute(
        text(f'SELECT {LINE_COLUMNS} FROM dbo."TBordereauLigne" WHERE id_bordereau = :i ORDER BY ligne'), {"i": bordereau_id}
    ).mappings().all()], header["periode"])
    counts = _write_fused_quittances(
        db, lines, header["tc"], header["periode"], header["date_reception"], _fusion_tag(bordereau_id, 0, "", ""),
        str(user.get("sub", "")),
    )
    db.execute(
        text("""UPDATE dbo."TBordereauCie" SET fusionne = 'O', date_fusion = now(), fusion_par = :u WHERE id_bordereau = :i"""),
        {"i": bordereau_id, "u": str(user.get("sub", ""))[:60]},
    )
    db.commit()
    return {**summary, **counts, "fusionne": True}


@router.delete("/{bordereau_id}/fusion", status_code=204)
def cancel_fusion(bordereau_id: int, db: Session = Depends(get_db)) -> None:
    _ensure_tables(db)
    _remove_fused_quittances(db, _fusion_tag(bordereau_id, 0, "", ""))
    db.execute(
        text("""UPDATE dbo."TBordereauCie" SET fusionne = 'N', date_fusion = NULL, fusion_par = NULL WHERE id_bordereau = :i"""),
        {"i": bordereau_id},
    )
    db.commit()
