"""Saisie des frais généraux, as in the legacy software.

A frais général is a TDepense row of the agency: Typ_dep 'D' (frais généraux W.J, types D01..D16) or 'F' (M.J, F01..F17),
code_type from ttype_dep, mod_dep the payment mode (C chèque, V virement, E espèces, T traite, B carte bancaire), num_cheq the pièce,
objet_dep the observation and code_banque the agency account it is paid from. num_dep is numbered per Typ_dep.
"""
from datetime import date, datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import require_current_user
from app.database import get_db


# A normal module (400): every user given it in "Access users" may use it.
router = APIRouter(prefix="/api/frais-generaux", tags=["Frais généraux"], dependencies=[Depends(require_current_user)])

# Only the W.J frais are entered now; the M.J ones (Typ_dep 'F') stay in TDepense as history. As in the legacy software,
# the frais accounts also get the recettes ('E', the commissions of the companies' feuilles de caisse transferred to
# them: "COM FC GAT DU 15/10/2026", types E01..E10) and the sorties diverses ('S'): the état détaillé of the account
# lists them all (crédit 'E', débit 'D' and 'S').
NATURES = {"D": "Frais Généraux (W.J)", "E": "Recettes diverses", "S": "Sorties diverses"}
NATURE_CODES = "".join(NATURES)
MODES = {"C": "Chèque", "V": "Virement", "E": "Espèces", "T": "Traite", "B": "Carte bancaire"}
# Types no longer offered when a frais is entered (companies the agency no longer works with); their history stays.
HIDDEN_TYPES = {"RCOMM STAR M. JEMMALI", "RCOMM BIAT ASSUR M. JEMMALI", "RCOMM MAE W. JEMMALI"}
# Types left out of the état des frais généraux (and no longer entered): « Entrées diverses ».
HIDDEN_ETAT_CODES = ["E01"]
# E01 is offered again when a recette is entered, under the name the agency gives it.
TYPE_LABELS = {"E01": "Recettes diverses"}
# Recettes diverses (E01) is offered under the frais généraux (W.J) too; entered there, it is saved as a recette ('E').
SHARED_TYPES = {"D": [("E01", "E")]}


def _label_key(label: Any) -> str:
    return " ".join(str(label or "").upper().split())


def _plain(row: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in dict(row).items():
        if hasattr(value, "isoformat"):
            value = value.isoformat()
        elif isinstance(value, str):
            value = value.strip()
        out[key] = value
    return out


def _fail(exc: SQLAlchemyError) -> HTTPException:
    return HTTPException(status_code=503, detail=f"Base de données indisponible : {str(getattr(exc, 'orig', exc))[:200]}")


class FraisCreate(BaseModel):
    nature: str = Field(pattern=f"^[{NATURE_CODES}]$")
    code_type: str = Field(min_length=1, max_length=10)
    mode: str = Field(pattern="^[CVETB]$")
    date_dep: date
    num_piece: str | None = Field(default=None, max_length=20)
    date_piece: date | None = None
    code_banque: str | None = Field(default=None, max_length=15)
    montant: float = Field(gt=0)
    observation: str | None = Field(default=None, max_length=50)


@router.get("/options")
def options(db: Session = Depends(get_db)) -> dict[str, Any]:
    """The natures with their types of frais, the payment modes, all the agency accounts of Gestion des banques not
    archived (frais_generaux: the ones of Type_Dep 'D', the only ones the screen offers for the nature Frais Généraux; a
    sortie or a recette diverse is also paid from a company's account) and the last frais généraux account used per nature, preselected."""
    try:
        types = db.execute(text(
            'SELECT TRIM(code_type) AS code_type, TRIM(libelle) AS libelle, TRIM(typ_dep) AS nature FROM dbo.ttype_dep '
            "WHERE TRIM(typ_dep) IN :natures ORDER BY code_type"
        ).bindparams(bindparam("natures", expanding=True)), {"natures": list(NATURES)}).mappings().all()
        banks = db.execute(text(
            'SELECT TRIM(code_banque) AS code_banque, TRIM(nom_banque) AS nom_banque, '
            "TRIM(COALESCE(\"Type_Dep\", '')) = 'D' AS frais_generaux FROM dbo.\"TBanque\" "
            'WHERE COALESCE("Archive", FALSE) = FALSE ORDER BY frais_generaux DESC, code_banque'
        )).mappings().all()
        last = db.execute(text(
            'SELECT DISTINCT ON ("Typ_dep") TRIM("Typ_dep") AS nature, TRIM(code_banque) AS code_banque FROM dbo."TDepense" '
            "WHERE TRIM(\"Typ_dep\") IN :natures AND TRIM(code_banque) IN (SELECT TRIM(code_banque) FROM dbo.\"TBanque\" "
            "WHERE TRIM(\"Type_Dep\") = 'D' AND COALESCE(\"Archive\", FALSE) = FALSE) ORDER BY \"Typ_dep\", num_dep DESC"
        ).bindparams(bindparam("natures", expanding=True)), {"natures": list(NATURES)}).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    def offered(code: str) -> list[dict[str, Any]]:
        shared = SHARED_TYPES.get(code, [])
        return [{**dict(t), "libelle": TYPE_LABELS.get(t["code_type"], t["libelle"])} for t in types
                if (t["nature"] == code or (t["code_type"], t["nature"]) in shared) and _label_key(t["libelle"]) not in HIDDEN_TYPES]

    return {
        "natures": [{"code": code, "libelle": label, "types": offered(code)} for code, label in NATURES.items()],
        "modes": [{"code": code, "libelle": label} for code, label in MODES.items()],
        "banques": [dict(row) for row in banks],
        "banque_par_nature": {row["nature"]: row["code_banque"] for row in last},
    }


@router.get("")
def list_frais(
    nature: str = Query("D", pattern=f"^[TF{NATURE_CODES}]$"), debut: date | None = None, fin: date | None = None,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """The frais of a nature between two dates (by default the current month), newest first. T (tous): the dépenses
    (frais généraux, D) and the recettes (E) together, with the total of each."""
    today = date.today()
    debut = debut or today.replace(day=1)
    fin = fin or today
    try:
        rows = db.execute(text("""
            SELECT d.num_dep, d.date_dep, TRIM(d.code_type) AS code_type, TRIM(t.libelle) AS libelle, TRIM(d.mod_dep) AS mode,
                   TRIM(d.num_cheq) AS num_piece, d.date_cheq AS date_piece, TRIM(d.code_banque) AS code_banque,
                   d.mont_dep AS montant, TRIM(d.objet_dep) AS observation, COALESCE(d."Comptabiliser", 'N') = 'O' AS comptabilise,
                   TRIM(d."Typ_dep") AS nature
            FROM dbo."TDepense" d LEFT JOIN dbo.ttype_dep t ON TRIM(t.code_type) = TRIM(d.code_type)
            WHERE TRIM(d."Typ_dep") = ANY(:natures) AND d.date_dep >= :debut AND d.date_dep < :fin
              AND NOT (COALESCE(TRIM(d.code_type), '') = ANY(:hidden))
            ORDER BY d.date_dep DESC, d.num_dep DESC
        """), {"natures": ["D", "E"] if nature == "T" else [nature], "debut": debut, "fin": fin + timedelta(days=1), "hidden": HIDDEN_ETAT_CODES}).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    items = [_plain(row) for row in rows]
    depenses = round(sum(float(row["montant"] or 0) for row in items if row["nature"] != "E"), 3)
    recettes = round(sum(float(row["montant"] or 0) for row in items if row["nature"] == "E"), 3)
    return {"items": items, "total": round(depenses + recettes, 3), "total_depenses": depenses, "total_recettes": recettes}


@router.post("", status_code=201)
def create_frais(payload: FraisCreate, db: Session = Depends(get_db)) -> dict[str, Any]:
    for code_type, nature in SHARED_TYPES.get(payload.nature, []):
        if payload.code_type.strip() == code_type:
            payload.nature = nature
    try:
        known = db.execute(
            text("SELECT 1 FROM dbo.ttype_dep WHERE TRIM(code_type) = :c AND TRIM(typ_dep) = :n"),
            {"c": payload.code_type.strip(), "n": payload.nature},
        ).first()
        if known is None:
            raise HTTPException(status_code=422, detail="Ce type de frais n’appartient pas à la nature choisie.")
        # No sequence in this database: the next number of the nature, under a lock so two entries cannot share it.
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('dbo.TDepense.num_dep'))"))
        number = db.execute(
            text('SELECT COALESCE(MAX(num_dep), 0) + 1 FROM dbo."TDepense" WHERE "Typ_dep" = :n'), {"n": payload.nature}
        ).scalar_one()
        db.execute(text("""
            INSERT INTO dbo."TDepense" (num_dep, "Typ_dep", date_dep, mont_dep, objet_dep, code_banque, num_cheq, date_cheq,
                code_client, sinistre, mod_dep, code_type, "Comptabiliser", "Validation", "Create_Date")
            VALUES (:num, :nature, :date_dep, :montant, :objet, :banque, :piece, :date_piece,
                '', '', :mode, :code_type, 'N', 'N', :now)
        """), {
            "num": number, "nature": payload.nature, "date_dep": payload.date_dep, "montant": round(payload.montant, 3),
            "objet": (payload.observation or "").strip() or None, "banque": (payload.code_banque or "").strip() or None,
            "piece": (payload.num_piece or "").strip() or None, "date_piece": payload.date_piece or payload.date_dep,
            "mode": payload.mode, "code_type": payload.code_type.strip(), "now": datetime.now(),
        })
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"num_dep": number, "nature": payload.nature}


# ---------------------------------------------------------------------------------------------
# Suppression dépense technique / diverse et recette diverse (legacy screen)
# ---------------------------------------------------------------------------------------------
# The natures it offers: frais généraux W.J / M.J, techniques (sinistres, ristournes, experts), sorties and recettes diverses.
DELETABLE = "DTSEF"
# The legacy archive of the dépenses deleted: the row, Mouvement 'S', the day, the hour and the user.
ARCHIVE_COLUMNS = (
    'num_dep, "Typ_dep", date_dep, mont_dep, objet_dep, code_banque, num_cheq, date_cheq, code_client, num_police, sinistre, '
    'num_quittance, mod_dep, code_type, "Comptabiliser", "Date_Comptabiliser", "Validation"'
)


@router.get("/suppression")
def deletable_expenses(nature: str = Query("D", pattern=f"^[{DELETABLE}]$"), q: str = Query("", max_length=50), db: Session = Depends(get_db)) -> dict[str, Any]:
    """The 100 latest dépenses of a nature, or those whose number, objet, pièce, client, sinistre, quittance or amount match."""
    word = q.strip()
    found = """ AND (CAST(d.num_dep AS text) LIKE :start OR d.objet_dep ILIKE :any OR d.num_cheq ILIKE :any OR TRIM(d.code_client) = :word
                OR d.sinistre ILIKE :any OR d.num_quittance ILIKE :any OR d.num_police ILIKE :any
                OR TO_CHAR(ROUND(d.mont_dep::numeric, 3), 'FM999999990.000') LIKE :amount
                OR TRIM(d.code_client) IN (SELECT TRIM(k.code_client) FROM dbo."TClient" k WHERE k.nom_client ILIKE :any AND TRIM(k.code_client) <> ''))"""
    escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    try:
        rows = db.execute(text(f"""
            SELECT d.num_dep, d.date_dep, TRIM(d.mod_dep) AS mode, d.mont_dep AS montant, TRIM(d.code_type) AS code_type, TRIM(t.libelle) AS libelle,
                   TRIM(d.objet_dep) AS objet, TRIM(d.code_banque) AS code_banque, TRIM(b.num_compte_b) AS num_compte, TRIM(d.num_cheq) AS num_piece,
                   d.date_cheq AS date_piece, TRIM(d.num_quittance) AS num_quittance, TRIM(d.num_police) AS num_police, TRIM(d.sinistre) AS sinistre,
                   TRIM(d.code_client) AS code_client, TRIM(c.nom_client) AS nom_client,
                   COALESCE(d."Comptabiliser", 'N') = 'O' AS comptabilise, d."Date_Comptabiliser" AS date_comptabiliser
            FROM (SELECT * FROM dbo."TDepense" d WHERE TRIM(d."Typ_dep") = :n{found if word else ''} ORDER BY d.num_dep DESC LIMIT 100) d
            LEFT JOIN LATERAL (SELECT libelle FROM dbo.ttype_dep t WHERE TRIM(t.code_type) = TRIM(d.code_type) LIMIT 1) t ON TRUE
            LEFT JOIN LATERAL (SELECT num_compte_b FROM dbo."TBanque" b WHERE TRIM(b.code_banque) = TRIM(d.code_banque) LIMIT 1) b ON TRUE
            LEFT JOIN LATERAL (SELECT nom_client FROM dbo."TClient" c WHERE TRIM(c.code_client) = TRIM(d.code_client) AND TRIM(d.code_client) <> '' LIMIT 1) c ON TRUE
            ORDER BY d.num_dep DESC
        """), {"n": nature, **({"word": word, "start": f"{escaped}%", "any": f"%{escaped}%", "amount": f"{escaped.replace(',', '.').replace(' ', '')}%"} if word else {})}).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    return {"items": [_plain(row) for row in rows]}


@router.delete("/{nature}/{number}", status_code=204)
def delete_frais(nature: str, number: int, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> Response:
    """Deletes a dépense / recette not comptabilisée, kept in dbo."STDepense" as the legacy does. The payment of a
    ristourne deleted: the ristourne is to pay again (its solde goes back up)."""
    if len(nature) != 1 or nature not in DELETABLE:
        raise HTTPException(status_code=404, detail="Nature de dépense inconnue.")
    key = {"n": nature, "num": number}
    where = 'TRIM("Typ_dep") = :n AND num_dep = :num'
    try:
        rows = db.execute(text(
            f'SELECT COALESCE("Comptabiliser", \'N\') AS c, mont_dep, TRIM(num_quittance) AS quittance FROM dbo."TDepense" WHERE {where} FOR UPDATE'), key).all()
        if not rows:
            raise HTTPException(status_code=404, detail=f"Dépense n° {number} introuvable : elle est peut-être déjà supprimée.")
        if len(rows) > 1:
            raise HTTPException(status_code=409, detail=f"Plusieurs dépenses portent le n° {number} : suppression refusée.")
        row = rows[0]
        if row.c == "O":
            raise HTTPException(status_code=409, detail=f"Dépense n° {number} comptabilisée : elle ne peut pas être supprimée.")
        now = datetime.now(timezone(timedelta(hours=1))).replace(tzinfo=None, microsecond=0)  # Tunisia
        db.execute(text(
            f'INSERT INTO dbo."STDepense" ({ARCHIVE_COLUMNS}, "Mouvement", "Date_Mvt", "Heure_Mvt", "Utilisateur") '
            f"SELECT {ARCHIVE_COLUMNS}, 'S', :day, :hour, :user FROM dbo.\"TDepense\" WHERE {where}"
        ), {**key, "day": datetime(now.year, now.month, now.day), "hour": now.replace(year=1900, month=1, day=1), "user": str(user.get("sub") or "")[:30]})
        db.execute(text(f'DELETE FROM dbo."TDepense" WHERE {where}'), key)
        if nature == "T" and row.quittance:
            db.execute(text("""
                UPDATE dbo."TQuittance" q SET
                    solde_quittance = LEAST(COALESCE(q.montant_quittance, 0), ROUND((COALESCE(q.solde_quittance, 0) + :montant)::numeric, 3)),
                    "Date_Reglement" = (SELECT MAX(d.date_dep) FROM dbo."TDepense" d WHERE TRIM(d."Typ_dep") = 'T' AND TRIM(d.num_quittance) = :quittance)
                WHERE TRIM(q.num_quittance) = :quittance AND TRIM(q.type_quittance) = 'R'
            """), {"montant": float(row.mont_dep or 0), "quittance": row.quittance})
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return Response(status_code=204)


# ---------------------------------------------------------------------------------------------
# Etat détaillé des comptes dépenses (legacy « Mouvement Comptes Dépense », ImpMvtCompte)
# ---------------------------------------------------------------------------------------------
# A compte dépense is a type of frais (ttype_dep: W. Fonctionnement des locaux, RCOMM GAT W. JEMMALI, Entrées diverses…).
# Its movements between two dates: a recette (Typ_dep 'E') is a crédit, a dépense (D, F, S) a débit. Solde de départ:
# every movement of the account before the first day (RCOMM GAT at 01/10/2026: 1 698 219,67, as the legacy); solde:
# départ + crédits − débits.
ACCOUNT_NATURES = ["D", "E", "S", "F"]


@router.get("/comptes")
def expense_accounts(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    """The comptes dépense: every type of frais (dépenses, recettes, sorties, M.J), in the order of their codes."""
    try:
        rows = db.execute(text(
            "SELECT TRIM(code_type) AS code_type, TRIM(libelle) AS libelle, TRIM(typ_dep) AS nature FROM dbo.ttype_dep "
            "WHERE TRIM(typ_dep) = ANY(:natures) ORDER BY code_type"
        ), {"natures": ACCOUNT_NATURES}).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    return [dict(row) for row in rows]


@router.get("/compte")
def expense_account_statement(
    code_type: str = Query(..., min_length=1, max_length=10), debut: date = Query(...), fin: date = Query(...),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """The movements of a compte dépense between debut and fin, with the solde de départ and the solde."""
    if fin < debut:
        raise HTTPException(status_code=422, detail="La date de fin précède la date de début.")
    code = code_type.strip()
    try:
        account = db.execute(text("SELECT TRIM(code_type) AS code_type, TRIM(libelle) AS libelle, TRIM(typ_dep) AS nature "
                                  "FROM dbo.ttype_dep WHERE TRIM(code_type) = :c"), {"c": code}).mappings().first()
        if account is None:
            raise HTTPException(status_code=404, detail=f"Compte {code} introuvable.")
        depart = db.execute(text("""
            SELECT COALESCE(SUM(CASE WHEN TRIM("Typ_dep") = 'E' THEN mont_dep ELSE -mont_dep END), 0)
            FROM dbo."TDepense" WHERE TRIM(code_type) = :c AND TRIM("Typ_dep") = ANY(:natures) AND date_dep < :debut
        """), {"c": code, "natures": ACCOUNT_NATURES, "debut": debut}).scalar()
        rows = db.execute(text("""
            SELECT d.num_dep, TRIM(d."Typ_dep") AS nature, d.date_dep::date AS date_dep, TRIM(d.objet_dep) AS libelle,
                   CASE WHEN TRIM(d."Typ_dep") = 'E' THEN 0 ELSE d.mont_dep END AS debit,
                   CASE WHEN TRIM(d."Typ_dep") = 'E' THEN d.mont_dep ELSE 0 END AS credit,
                   TRIM(d.mod_dep) AS mode, TRIM(d.num_cheq) AS num_piece, TRIM(d.code_banque) AS code_banque
            FROM dbo."TDepense" d
            WHERE TRIM(d.code_type) = :c AND TRIM(d."Typ_dep") = ANY(:natures) AND d.date_dep >= :debut AND d.date_dep < :fin
            ORDER BY d.date_dep, d.num_dep
        """), {"c": code, "natures": ACCOUNT_NATURES, "debut": debut, "fin": fin + timedelta(days=1)}).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    items = [{**_plain(row), "mode_libelle": MODES.get(str(row["mode"] or "").strip(), row["mode"])} for row in rows]
    debit = round(sum(float(item["debit"] or 0) for item in items), 3)
    credit = round(sum(float(item["credit"] or 0) for item in items), 3)
    depart = round(float(depart or 0), 3)
    return {"compte": dict(account), "solde_depart": depart, "total_debit": debit, "total_credit": credit,
            "solde": round(depart + credit - debit, 3), "items": items}
