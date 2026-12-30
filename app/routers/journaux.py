"""Journaux techniques, as in the legacy software:

- Journal d'encaissement (JEQ): the premium receipts (TQuittance, type P) of a company not yet declared to it. The ones
  chosen are "comptabilisées" on the journal date: TQuittance and their client settlement lines (RDetRegCli) get
  Comptabiliser = 'O' and Date_Comptabiliser = that date. A receipt only partly paid is declared for its new acomptes
  (the RDetRegCli lines), the receipt itself staying to declare.
- Journal de dépense: the claim and rebate payments (TDepense, Typ_dep 'T' whose type has Nat_quit S or R) of a company,
  comptabilisées the same way.

The journal number is the date (yyyymmdd), Validation stays 'N' (validated by the company later), like the legacy software.

Encaissements validated one by one ("Valider" in the journal d'encaissement) are declared on the day of the validation;
dbo."TEncaissementValide" keeps which client settlement lines were validated and when, so the feuille de caisse counts
them on that day instead of the day the client paid (the client's payment itself, TRegCli, is not changed).

"Valider" in the feuille de caisse of a company on a day (the 15th or the end of the month) declares on that day every
encaissement still to declare (or the ones chosen in the journal d'encaissement) and every claim and rebate payment
still to comptabiliser (dbo."TDepenseValide": counted in that day's feuille); dbo."TFeuilleCaisseValide" keeps the
validated feuilles (one per company and day).
"""
import json
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import require_current_user
from app.database import get_db
from app.agences import HAMMAMET_VILLE_SQL
from app.routers.access import is_admin
from app.routers.clients import ensure_contact_columns
from app.routers.impayes import FIRST_ADDRESS


router = APIRouter(prefix="/api/journaux", tags=["Journaux techniques"], dependencies=[Depends(require_current_user)])

EPS = 0.0005


def _plain(row: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in dict(row).items():
        if hasattr(value, "isoformat"):
            value = value.isoformat()
        elif value.__class__.__name__ == "Decimal":
            value = float(value)
        elif isinstance(value, str):
            value = value.strip()
        out[key] = value
    return out


def _fail(exc: SQLAlchemyError) -> HTTPException:
    return HTTPException(status_code=503, detail=f"Base de données indisponible : {exc.__class__.__name__}.")


# Companies the agency keeps no journal or feuille de caisse for.
# BH ASSURANCES has its journals and feuille de caisse like the others.
# BIAT archived (26/12/2026): 3 polices, its last quittance entered in 2007.
EXCLUDED_COMPANIES = ["STAR", "SALIM", "MAE", "EL AMANA TAKAFUL", "EUROP ASSISTANCE", "BIAT"]


@router.get("/compagnies")
def companies(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    """The companies, with the agent code and address printed on the journals."""
    try:
        rows = db.execute(
            text(
                'SELECT code_compagnie, TRIM(nom_compagnie) AS nom_compagnie, TRIM("Code_Agent") AS code_agent, '
                'TRIM("Adresse_Compagnie") AS adresse, TRIM("Ville_Compagnie") AS ville FROM dbo."TCompagnie" '
                "WHERE UPPER(TRIM(nom_compagnie)) <> ALL(:excluded) ORDER BY nom_compagnie"
            ),
            {"excluded": EXCLUDED_COMPANIES},
        ).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    return [_plain(row) for row in rows]


# ---------------------------------------------------------------------------------------------
# Journal d'encaissement
# ---------------------------------------------------------------------------------------------

# Receipts of the company still to declare: every quittance a client paid something on (dbo."RDetRegCli", one line per
# quittance settled, with the TRegCli date) by the journal date and not declared yet, whatever its échéance; with `done`
# the ones declared on that date.
# declared_before / at_day / pending: the settlement lines declared before the date, on the date, not yet.
RECEIPTS_SQL = """
WITH paid AS MATERIALIZED (
    -- the client settlement lines not declared yet, paid by the journal date (since 1 January of the year before: older
    -- lines never declared are leftovers of 2005-2006 test quittances, not encaissements to declare now)
    -- To declare: Comptabiliser 'N', no Date_Comptabiliser, and at least 100 millimes paid on the quittance.
    SELECT TRIM(d."Num_quitance") AS num_quittance
    FROM dbo."RDetRegCli" d JOIN dbo."TRegCli" t ON t.num_reg_cli = d."Num_reg_cli"
    WHERE TRIM(d."Comptabiliser") = 'N' AND d."Date_Comptabiliser" IS NULL
      AND t.date_reg_cli >= date_trunc('year', CAST(:day AS date)) - INTERVAL '1 year'
    GROUP BY 1
    HAVING SUM(CASE WHEN t.date_reg_cli < :next_day THEN COALESCE(d."Montant", 0) ELSE 0 END) >= 0.0995
      -- the journal of a period: the quittances whose latest payment still to declare is in it (all of that quittance's
      -- payments still to declare are then in this journal, as in "Lister")
      AND (CAST(:pending_from AS date) IS NULL
           OR (MAX(t.date_reg_cli) >= CAST(:pending_from AS date) AND MAX(t.date_reg_cli) < :next_day))
),
q AS MATERIALIZED (
    SELECT q.* FROM dbo."TQuittance" q
    WHERE COALESCE(NULLIF(TRIM(q.type_quittance), ''), 'P') = 'P' AND COALESCE(q.annule, 'N') <> 'O'
      AND (
        (COALESCE(q."Comptabiliser", 'N') <> 'O' AND TRIM(q.num_quittance) IN (SELECT num_quittance FROM paid))
        OR (:done AND q."Date_Comptabiliser" >= :done_from AND q."Date_Comptabiliser" < :next_day)
        OR (:done AND EXISTS (
            SELECT 1 FROM dbo."RDetRegCli" d WHERE TRIM(d."Num_quitance") = TRIM(q.num_quittance)
              AND d."Comptabiliser" = 'O' AND d."Date_Comptabiliser" >= :done_from AND d."Date_Comptabiliser" < :next_day))
      )
      AND (CAST(:numbers AS text[]) IS NULL OR TRIM(q.num_quittance) = ANY(CAST(:numbers AS text[])))
),
pol AS (
    SELECT DISTINCT ON (TRIM(num_int)) TRIM(num_int) AS num_int, TRIM(num_police) AS num_police, code_compagnie
    FROM dbo."TPolice" WHERE TRIM(num_int) IN (SELECT TRIM(num_int) FROM q)
    ORDER BY TRIM(num_int), effet DESC NULLS LAST
),
reg AS (
    SELECT TRIM(d."Num_quitance") AS num_quittance,
           SUM(CASE WHEN d."Comptabiliser" = 'O' AND d."Date_Comptabiliser" < :done_from THEN d."Montant" ELSE 0 END) AS declared_before,
           SUM(CASE WHEN d."Comptabiliser" = 'O' AND d."Date_Comptabiliser" >= :done_from AND d."Date_Comptabiliser" < :next_day THEN d."Montant" ELSE 0 END) AS at_day,
           MAX(CASE WHEN d."Comptabiliser" = 'O' AND d."Date_Comptabiliser" >= :done_from AND d."Date_Comptabiliser" < :next_day THEN d."Date_Comptabiliser" END) AS declared_on,
           SUM(CASE WHEN TRIM(d."Comptabiliser") = 'N' AND d."Date_Comptabiliser" IS NULL THEN d."Montant" ELSE 0 END) AS pending
    FROM dbo."RDetRegCli" d
    WHERE TRIM(d."Num_quitance") IN (SELECT TRIM(num_quittance) FROM q)
    GROUP BY 1
),
-- What the clients paid on each quittance (RDetRegCli, with the TRegCli date and pièce; TRDetRegCli is its copy
-- frozen on 02/03/2012), shown in the journal for information.
treg AS (
    SELECT TRIM(d."Num_quitance") AS num_quittance, SUM(d."Montant") AS regle, MAX(t.date_reg_cli) AS date_reglement,
           BOOL_OR(t.date_reg_cli >= CAST(:reg_debut AS date) AND t.date_reg_cli < CAST(:reg_fin AS date) + 1) AS in_period,
           STRING_AGG(DISTINCT TRIM(t.num_piece), ', ') FILTER (WHERE TRIM(t.num_piece) <> '') AS pieces_reglement
    FROM dbo."RDetRegCli" d LEFT JOIN dbo."TRegCli" t ON t.num_reg_cli = d."Num_reg_cli"
    WHERE TRIM(d."Num_quitance") IN (SELECT TRIM(num_quittance) FROM q)
    GROUP BY 1
)
SELECT TRIM(q.num_quittance) AS num_quittance, TRIM(q.tc) AS tc, q.echeance, p.num_police, TRIM(q."Code_Agence") AS code_agence,
       p.code_compagnie, TRIM(k.nom_compagnie) AS nom_compagnie,
       COALESCE(tr.regle, 0) AS regle, tr.date_reglement, tr.pieces_reglement,
       TRIM(q.code_client) AS code_client,
       (SELECT TRIM(c.nom_client) FROM dbo."TClient" c WHERE TRIM(c.code_client) = TRIM(q.code_client) LIMIT 1) AS assure,
       COALESCE(q.prime_net, 0) AS prime_net, COALESCE(q.frais_quit, 0) AS frais_quit, COALESCE(q.montant_quittance, 0) AS montant_quittance,
       COALESCE(q.prime_total, q.montant_quittance, 0) AS prime_total,
       COALESCE(q.solde_quittance, 0) AS solde_quittance, COALESCE(q.commission, 0) AS commission, COALESCE(q.timbre, 0) AS timbre,
       COALESCE(q.cout_attestation, 0) AS frais, q."Comptabiliser" = 'O' AND q."Date_Comptabiliser" >= :done_from AND q."Date_Comptabiliser" < :next_day AS declared_today,
       COALESCE(r.declared_on, q."Date_Comptabiliser") AS date_comptabilise,
       (SELECT MAX(TRIM(v."Utilisateur")) FROM dbo."TEncaissementValide" v WHERE TRIM(v."Num_quitance") = TRIM(q.num_quittance)
          AND v."Date_Validation" >= :done_from AND v."Date_Validation" < :next_day) AS valide_par,
       COALESCE(r.declared_before, 0) AS declared_before, COALESCE(r.at_day, 0) AS at_day, COALESCE(r.pending, 0) AS pending,
       TRIM(q.num_quittance) IN (SELECT num_quittance FROM paid) AS to_declare
FROM q
JOIN pol p ON p.num_int = TRIM(q.num_int)
JOIN dbo."TCompagnie" k ON k.code_compagnie = p.code_compagnie
LEFT JOIN reg r ON r.num_quittance = TRIM(q.num_quittance)
LEFT JOIN treg tr ON tr.num_quittance = TRIM(q.num_quittance)
-- One company, or all those the agency keeps journals for.
WHERE (CAST(:compagnie AS integer) IS NULL OR p.code_compagnie = CAST(:compagnie AS integer))
  AND UPPER(TRIM(k.nom_compagnie)) <> ALL(:excluded)
  -- With `regles`, only the quittances with a client settlement (and, between two dates, settled in them).
  AND (NOT :regles OR (tr.date_reglement IS NOT NULL AND COALESCE(tr.regle, 0) > 0.0005
                       AND (CAST(:reg_debut AS date) IS NULL OR tr.in_period)))
ORDER BY q.echeance, TRIM(q.num_quittance)
"""


def _receipt(row: Any) -> dict[str, Any]:
    """One journal line: declared on the date (comptabilise) or to declare, for its balance (S) or its new acomptes (A).
    The amount is that of the client settlement lines (RDetRegCli) declared that day / still to declare, as the legacy JEQ
    (PS_Feuille_de_caisse_NonValider) and the feuille de caisse: not the montant of the quittance less what was declared
    before, which is more when a payment of the quittance was declared on another day or is missing (JEQ GAT 30/12/2026).
    Without any such line, the montant less what was declared before."""
    item = _plain(row)
    paid = item["solde_quittance"] <= EPS
    rest = item["montant_quittance"] - item["declared_before"]
    if item.pop("declared_today"):
        done, kind, amount = True, "S", item["at_day"] if item["at_day"] > EPS else rest
    elif item["at_day"] > EPS:
        done, kind, amount = True, "A", item["at_day"]
    elif not paid and item["pending"] > EPS:
        done, kind, amount = False, "A", item["pending"]
    else:
        done, kind, amount = False, "S", item["pending"] if item["pending"] > EPS else rest
    if not done:
        item["date_comptabilise"] = None
    item.update({
        "comptabilise": done,
        "a_s": kind,
        "montant": round(amount, 3),
        "prime_cout": round(item["prime_net"] + item["frais_quit"], 3),
        # The commission is declared with the balance, not with the acomptes.
        "comm": item["commission"] if kind == "S" else 0,
        "paye": paid,
        # as the legacy JEQ: an acompte still to declare (the quittance not fully paid) is not in the journal
        "hors_journal": not done and not paid,
    })
    return item


def _pending_part(item: dict[str, Any]) -> dict[str, Any]:
    """The part still to declare of a quittance also declared in the journal (paid again since): its own line, unticked."""
    paid = item["paye"]
    return {**item, "comptabilise": False, "date_comptabilise": None, "a_s": "S" if paid else "A", "montant": round(item["pending"], 3),
            "comm": item["commission"] if paid else 0, "partie": "a_declarer", "hors_journal": not paid}


def _receipts(db: Session, compagnie: int | None, day: date, done: bool, numbers: list[str] | None = None,
              regles: bool = False, reg_debut: date | None = None, reg_fin: date | None = None,
              done_from: date | None = None, pending_from: date | None = None) -> list[dict[str, Any]]:
    """The lines to declare on `day`, and with `done` those declared from `done_from` (default: that day) to `day`."""
    _ensure_validated(db)
    rows = db.execute(
        text(RECEIPTS_SQL),
        {"compagnie": compagnie, "day": day, "next_day": day + timedelta(days=1), "done": done, "numbers": numbers,
         "done_from": done_from or day, "pending_from": pending_from,
         "excluded": EXCLUDED_COMPANIES, "regles": regles, "reg_debut": reg_debut, "reg_fin": reg_fin},
    ).mappings().all()
    # A quittance declared in the journal and paid again since (another pièce, not comptabilisée) is listed twice: the
    # part declared (ticked) and the part still to declare (unticked).
    items = []
    for row in rows:
        item = _receipt(row)
        items.append(item)
        if item["comptabilise"] and item.pop("to_declare") and item["pending"] > EPS:
            item["partie"] = "declaree"
            items.append(_pending_part(item))
        item.pop("to_declare", None)
    return items


@router.get("/encaissement")
def receipts_journal(
    compagnie: int | None = Query(default=None, description="Without it, every company"),
    date_journal: date = Query(..., alias="date"),
    comptabilises: bool = Query(default=False, description="Also the receipts declared on that date"),
    regles: bool = Query(default=False, description="Only the receipts with a client settlement"),
    debut: date | None = Query(default=None, description="With fin: settled between the two dates"),
    fin: date | None = None,
    periode: bool = Query(default=False, description="Kept for the callers: the lines declared are always those of the date"),
    journal: bool = Query(default=False, description="The journal of the date: only the lines to declare paid in its half month"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if bool(debut) != bool(fin):
        raise HTTPException(status_code=422, detail="Indiquez les deux dates.")
    if debut and fin and fin < debut:
        raise HTTPException(status_code=422, detail="La date de fin précède la date de début.")
    try:
        items = _receipts(db, compagnie, date_journal, comptabilises, regles=regles, reg_debut=debut, reg_fin=fin,
                          pending_from=_receipt_pending_start(date_journal) if journal else None)
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    return {"items": items, "num_jeq": date_journal.strftime("%Y%m%d"), "debut_periode": _period_start(date_journal).isoformat()}


def _period_start(day: date) -> date:
    """The journals are made on the 15th and at the end of the month: the period of a date starts on the 1st or the 16th."""
    return day.replace(day=1 if day.day <= 15 else 16)


def _is_period_end(day: date) -> bool:
    """A journal day: the 15th, the 30th (also in a month of 31 days) or the last day of the month (28, 29, 30, 31)."""
    return day.day in (15, 30) or (day + timedelta(days=1)).day == 1


def _pending_start(day: date) -> date:
    """A journal holds, as the legacy JEQ, the lines declared on its own date (Date_Comptabiliser); the 15th / end of month
    one also what was paid in its half month and is still to declare. The legacy software also declared on other days
    (14/11, 30/10...): such a date is a journal of its own, with only what was declared on it (nothing pending: an empty
    range)."""
    return _period_start(day) if _is_period_end(day) else day + timedelta(days=1)


def _receipt_pending_start(day: date) -> date | None:
    """Journal d'encaissement: a quittance still to declare (unticked) is shown on every date from its payment on (any day,
    every month), until it is ticked and declared (then only in the journal of that date). None: no lower bound."""
    return None


VALIDATED_DDL = """
CREATE TABLE IF NOT EXISTS dbo."TEncaissementValide" (
    "Num_reg_cli" integer NOT NULL,
    "Num_quitance" varchar(30) NOT NULL,
    "Date_Validation" date NOT NULL,
    "Montant" double precision,
    "Utilisateur" varchar(50),
    "Date_Saisie" timestamp,
    PRIMARY KEY ("Num_reg_cli", "Num_quitance")
)
"""
CASH_VALIDATED_DDL = [
    """CREATE TABLE IF NOT EXISTS dbo."TDepenseValide" (
        num_dep integer PRIMARY KEY,
        jour date NOT NULL,
        utilisateur varchar(50),
        date_saisie timestamp
    )""",
    """CREATE TABLE IF NOT EXISTS dbo."TFeuilleCaisseValide" (
        code_compagnie integer NOT NULL,
        jour date NOT NULL,
        quittances integer NOT NULL,
        encaissements numeric(14, 3) NOT NULL,
        depenses integer NOT NULL,
        montant_depenses numeric(14, 3) NOT NULL,
        utilisateur varchar(50),
        date_saisie timestamp NOT NULL,
        PRIMARY KEY (code_compagnie, jour)
    )""",
    # the agency account of the company and the cheque the feuille is paid with, given at the validation
    'ALTER TABLE dbo."TFeuilleCaisseValide" ADD COLUMN IF NOT EXISTS code_banque varchar(15)',
    'ALTER TABLE dbo."TFeuilleCaisseValide" ADD COLUMN IF NOT EXISTS num_cheque varchar(30)',
    # several cheques (their N° joined by « , »), and « Virement »: the feuille is also paid by an ordre de virement
    'ALTER TABLE dbo."TFeuilleCaisseValide" ALTER COLUMN num_cheque TYPE varchar(300)',
    'ALTER TABLE dbo."TFeuilleCaisseValide" ADD COLUMN IF NOT EXISTS virement boolean NOT NULL DEFAULT FALSE',
    # The ticks of the journal d'encaissement of a day (every line is ticked until it is unticked): kept so the journal
    # of that day shows the same choice when it is opened again, and used by "Valider" on the feuille of that day.
    """CREATE TABLE IF NOT EXISTS dbo."TJournalChoix" (
        jour date NOT NULL,
        num_quittance varchar(30) NOT NULL,
        coche boolean NOT NULL,
        utilisateur varchar(50),
        date_maj timestamp NOT NULL,
        PRIMARY KEY (jour, num_quittance)
    )""",
]
_validated_ready = False


def _ensure_validated(db: Session) -> None:
    global _validated_ready
    if not _validated_ready:
        db.execute(text(VALIDATED_DDL))
        db.execute(text(HORS_CAISSE_DDL))
        for statement in CASH_VALIDATED_DDL:
            db.execute(text(statement))
        db.commit()
        _validated_ready = True


def _declare_receipt(db: Session, line: dict[str, Any], day: date, name: str) -> int:
    """Declares one encaissement on `day`: its client settlement lines (and the quittance when it is paid in full), kept in
    TEncaissementValide so the feuille de caisse counts them on that day. Returns the number of settlement lines."""
    number = line["num_quittance"]
    settlements = db.execute(text(
        'SELECT d."Num_reg_cli" AS reg, COALESCE(d."Montant", 0) AS montant FROM dbo."RDetRegCli" d '
        'WHERE TRIM(d."Num_quitance") = :n AND COALESCE(d."Comptabiliser", \'N\') <> \'O\''
    ), {"n": number}).all()
    params = {"d": day, "n": number}
    if line["a_s"] == "S":
        db.execute(text(
            'UPDATE dbo."TQuittance" SET "Comptabiliser" = \'O\', "Date_Comptabiliser" = :d '
            'WHERE TRIM(num_quittance) = :n AND COALESCE("Comptabiliser", \'N\') <> \'O\''
        ), params)
    db.execute(text(
        'UPDATE dbo."RDetRegCli" SET "Comptabiliser" = \'O\', "Date_Comptabiliser" = :d '
        'WHERE TRIM("Num_quitance") = :n AND COALESCE("Comptabiliser", \'N\') <> \'O\''
    ), params)
    for reg, montant in settlements:
        db.execute(text(
            'INSERT INTO dbo."TEncaissementValide" ("Num_reg_cli", "Num_quitance", "Date_Validation", "Montant", "Utilisateur", "Date_Saisie") '
            "VALUES (:r, :n, :d, :m, :u, now() AT TIME ZONE 'Africa/Tunis') ON CONFLICT DO NOTHING"
        ), {"r": reg, "n": number, "d": day, "m": montant, "u": name})
    return len(settlements)


def _undeclare_receipt(db: Session, number: str, day: date, until: date | None = None) -> int:
    """Takes a quittance out of the journal of `day` (it was declared on that day, then unticked): its settlement lines
    declared on that day (with `until`: from `day` to `until`) are to declare again, and so is the quittance. Returns the
    number of settlement lines."""
    params = {"n": number, "d": day, "u": until or day}
    count = db.execute(text(
        "UPDATE dbo.\"RDetRegCli\" SET \"Comptabiliser\" = 'N', \"Date_Comptabiliser\" = NULL "
        "WHERE TRIM(\"Num_quitance\") = :n AND \"Comptabiliser\" = 'O' AND CAST(\"Date_Comptabiliser\" AS date) BETWEEN :d AND :u"
    ), params).rowcount
    db.execute(text(
        "UPDATE dbo.\"TQuittance\" SET \"Comptabiliser\" = 'N', \"Date_Comptabiliser\" = NULL "
        "WHERE TRIM(num_quittance) = :n AND \"Comptabiliser\" = 'O' AND CAST(\"Date_Comptabiliser\" AS date) BETWEEN :d AND :u"
    ), params)
    db.execute(text('DELETE FROM dbo."TEncaissementValide" WHERE TRIM("Num_quitance") = :n AND "Date_Validation" BETWEEN :d AND :u'), params)
    return count


def _unticked(db: Session, day: date) -> set[str]:
    rows = db.execute(text('SELECT TRIM(num_quittance) FROM dbo."TJournalChoix" WHERE jour = :d AND NOT coche'), {"d": day}).scalars()
    return set(rows)


@router.get("/encaissement/choix")
def receipt_choices(date_journal: date = Query(..., alias="date"), db: Session = Depends(get_db)) -> dict[str, Any]:
    """The ticks kept for the journal d'encaissement of the day: {num_quittance: ticked}; a quittance absent is ticked."""
    _ensure_validated(db)
    try:
        rows = db.execute(text('SELECT TRIM(num_quittance) AS n, coche FROM dbo."TJournalChoix" WHERE jour = :d'), {"d": date_journal}).all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    return {"choix": {n: bool(coche) for n, coche in rows}}


class Choix(BaseModel):
    num_quittance: str = Field(min_length=1, max_length=30)
    coche: bool


class ChoixJournal(BaseModel):
    date: date
    items: list[Choix] = Field(min_length=1, max_length=5000)


@router.put("/encaissement/choix")
def save_receipt_choices(payload: ChoixJournal, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Keeps ticks of the journal d'encaissement of the day (the last one wins)."""
    _ensure_validated(db)
    name = str(user.get("sub", ""))[:50]
    try:
        for item in payload.items:
            db.execute(text(
                'INSERT INTO dbo."TJournalChoix" (jour, num_quittance, coche, utilisateur, date_maj) '
                "VALUES (:d, :n, :c, :u, now() AT TIME ZONE 'Africa/Tunis') "
                'ON CONFLICT (jour, num_quittance) DO UPDATE SET coche = EXCLUDED.coche, utilisateur = EXCLUDED.utilisateur, date_maj = EXCLUDED.date_maj'
            ), {"d": payload.date, "n": item.num_quittance.strip(), "c": item.coche, "u": name})
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"enregistres": len(payload.items)}


@router.put("/encaissement/coche")
def tick_receipts(payload: ChoixJournal, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """A tick in the journal d'encaissement of a journal day (the 15th or the last day of the month, or another day the
    legacy software declared on) comptabilises the quittance on that day at once (Comptabiliser 'O', Date_Comptabiliser =
    the day); an untick takes a quittance declared on that day back out (to declare again). The tick is kept
    (TJournalChoix) like the other choices."""
    jour = payload.date
    _ensure_validated(db)
    # any day: a quittance can be declared on whatever date the journal is listed for (not only the 15th / end of month)
    name = str(user.get("sub", ""))[:50]
    wanted = {item.num_quittance.strip(): item.coche for item in payload.items if item.num_quittance.strip()}
    declared, withdrawn = [], []
    try:
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('journal:E:' || :j))"), {"j": jour.isoformat()})
        lines = _receipts(db, None, jour, True, sorted(wanted), regles=True)
        for line in lines:
            number = line["num_quittance"]
            if wanted.get(number) and not line["comptabilise"] and (line["paye"] or line["a_s"] == "A"):
                _declare_receipt(db, line, jour, name)
                declared.append(number)
            elif wanted.get(number) is False and line["comptabilise"]:
                # the settlement lines declared on the journal day
                _undeclare_receipt(db, number, jour, jour)
                withdrawn.append(number)
        for number, coche in wanted.items():
            db.execute(text(
                'INSERT INTO dbo."TJournalChoix" (jour, num_quittance, coche, utilisateur, date_maj) '
                "VALUES (:d, :n, :c, :u, now() AT TIME ZONE 'Africa/Tunis') "
                'ON CONFLICT (jour, num_quittance) DO UPDATE SET coche = EXCLUDED.coche, utilisateur = EXCLUDED.utilisateur, date_maj = EXCLUDED.date_maj'
            ), {"d": jour, "n": number, "c": coche, "u": name})
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"date": jour.isoformat(), "comptabilisees": declared, "retirees": withdrawn}


class ValiderEncaissement(BaseModel):
    num_quittance: str = Field(min_length=1, max_length=30)


@router.post("/encaissement/valider")
def validate_receipt(payload: ValiderEncaissement, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Validates one encaissement on the day of the validation (agency time): its client settlement lines are declared
    on that day (and the quittance when it is paid in full) and counted in that day's feuille de caisse."""
    _ensure_validated(db)
    number = payload.num_quittance.strip()
    name = str(user.get("sub", ""))[:50]
    try:
        day = db.execute(text("SELECT (now() AT TIME ZONE 'Africa/Tunis')::date")).scalar()
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('encaissement:' || :n))"), {"n": number})  # one validation at a time
        lines = [line for line in _receipts(db, None, day, False, [number], regles=True) if not line["comptabilise"]]
        if not lines:
            raise HTTPException(status_code=409, detail=f"L’encaissement de la quittance {number} est déjà validé (ou n’a pas de règlement client à déclarer).")
        line = lines[0]
        if not line["paye"] and line["a_s"] != "A":
            raise HTTPException(status_code=409, detail=f"Quittance {number} : le client n’a pas encore payé ce reste, il n’y a pas d’encaissement à valider.")
        settlements = _declare_receipt(db, line, day, name)
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"num_quittance": number, "date_validation": day.isoformat(), "montant": line["montant"], "a_s": line["a_s"],
            "code_compagnie": line["code_compagnie"], "valide_par": name, "lignes_reglement": settlements}


class ComptabiliserQuittances(BaseModel):
    compagnie: int
    date: date
    quittances: list[str] = Field(min_length=1, max_length=2000)


@router.post("/encaissement/comptabiliser")
def post_receipts(payload: ComptabiliserQuittances, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Declares the chosen receipts on the journal date (only those still to declare for this company)."""
    numbers = sorted({number.strip() for number in payload.quittances if number.strip()})
    try:
        lines = [line for line in _receipts(db, payload.compagnie, payload.date, False, numbers) if not line["comptabilise"]]
        params = {"d": payload.date}
        for line in lines:
            params["n"] = line["num_quittance"]
            if line["a_s"] == "S":
                db.execute(text(
                    'UPDATE dbo."TQuittance" SET "Comptabiliser" = \'O\', "Date_Comptabiliser" = :d '
                    'WHERE TRIM(num_quittance) = :n AND COALESCE("Comptabiliser", \'N\') <> \'O\''
                ), params)
            db.execute(text(
                'UPDATE dbo."RDetRegCli" SET "Comptabiliser" = \'O\', "Date_Comptabiliser" = :d '
                'WHERE TRIM("Num_quitance") = :n AND COALESCE("Comptabiliser", \'N\') <> \'O\''
            ), params)
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"comptabilisees": len(lines), "num_jeq": payload.date.strftime("%Y%m%d")}


# ---------------------------------------------------------------------------------------------
# Journal de dépense
# ---------------------------------------------------------------------------------------------

# The claim settlements paid by the compagnie (« Réglé par le siège », « Pris en charge », module Gestion des sinistres):
# never comptabilisés, they are in neither the journal de dépense nor the feuille de caisse (app table).
HORS_CAISSE_DDL = """
CREATE TABLE IF NOT EXISTS dbo."TDepenseHorsCaisse" (
    num_dep integer PRIMARY KEY, motif char(1) NOT NULL, utilisateur varchar(50), date_saisie timestamp
)
"""
NOT_HORS_CAISSE = 'NOT EXISTS (SELECT 1 FROM dbo."TDepenseHorsCaisse" h WHERE h.num_dep = d.num_dep)'

EXPENSES_SQL = """
WITH d AS MATERIALIZED (
    SELECT d.*, TRIM(COALESCE(to_jsonb(t)->>'Nat_quit', to_jsonb(t)->>'nat_quit')) AS nature, TRIM(t.libelle) AS libelle FROM dbo."TDepense" d
    LEFT JOIN dbo.ttype_dep t ON TRIM(t.code_type) = TRIM(d.code_type)
    -- Every dépense of type T (Typ_dep); S/R (the Nat_quit of its type) only when chosen.
    WHERE TRIM(d."Typ_dep") = 'T'
      -- as the legacy (joined to its client): a dépense saved without a code client is not listed (orphan legacy lines,
      -- e.g. 10611, the duplicate of 10614 on the same chèque, and 9037)
      AND COALESCE(TRIM(d.code_client), '') <> ''
      AND """ + NOT_HORS_CAISSE + """
      AND (CAST(:nature AS text) IS NULL OR TRIM(COALESCE(to_jsonb(t)->>'Nat_quit', to_jsonb(t)->>'nat_quit')) = CAST(:nature AS text))
      AND (
        -- To comptabiliser: Comptabiliser 'N' and no Date_Comptabiliser.
        (TRIM(d."Comptabiliser") = 'N' AND d."Date_Comptabiliser" IS NULL AND d.date_dep < :next_day
         AND (CAST(:pending_from AS date) IS NULL OR d.date_dep >= CAST(:pending_from AS date)))
        OR (:done AND d."Date_Comptabiliser" >= :done_from AND d."Date_Comptabiliser" < :next_day)
      )
      AND (CAST(:ids AS int[]) IS NULL OR d.num_dep = ANY(CAST(:ids AS int[])))
),
pol AS (
    SELECT DISTINCT ON (TRIM(num_police)) TRIM(num_police) AS num_police, code_compagnie, TRIM(num_imat) AS num_imat
    FROM dbo."TPolice" WHERE TRIM(num_police) IN (SELECT TRIM(num_police) FROM d)
    ORDER BY TRIM(num_police), effet DESC NULLS LAST
)
SELECT d.num_dep, d.nature, d.libelle, d.date_dep, COALESCE(d.mont_dep, 0) AS montant, TRIM(d.objet_dep) AS objet,
       COALESCE(NULLIF(TRIM(d.sinistre), ''), TRIM(d.num_quittance)) AS numero, TRIM(d.num_police) AS num_police, p.num_imat,
       TRIM(d.code_client) AS code_client,
       (SELECT TRIM(c.nom_client) FROM dbo."TClient" c WHERE TRIM(c.code_client) = TRIM(d.code_client) LIMIT 1) AS assure,
       TRIM(d.num_cheq) AS num_cheq, TRIM(d.code_banque) AS code_banque,
       COALESCE(d."Comptabiliser", 'N') = 'O' AS comptabilise, d."Date_Comptabiliser" AS date_comptabilise,
       p.code_compagnie, TRIM(k.nom_compagnie) AS nom_compagnie,
       -- D.Com: on a rebate, the commission of the rebated receipt
       CASE WHEN d.nature = 'R' THEN ABS(COALESCE((
           SELECT q.commission FROM dbo."TQuittance" q WHERE TRIM(q.num_quittance) = TRIM(d.num_quittance) LIMIT 1), 0)) ELSE 0 END AS d_com
FROM d
JOIN pol p ON p.num_police = TRIM(d.num_police)
JOIN dbo."TCompagnie" k ON k.code_compagnie = p.code_compagnie
-- One company, or all those the agency keeps journals for.
WHERE (CAST(:compagnie AS integer) IS NULL OR p.code_compagnie = CAST(:compagnie AS integer))
  AND UPPER(TRIM(k.nom_compagnie)) <> ALL(:excluded)
ORDER BY TRIM(k.nom_compagnie), TRIM(d.num_police), d.num_dep  -- as the legacy "Liste des dépenses": by police
"""


def _expenses(db: Session, compagnie: int | None, day: date, done: bool, nature: str | None = None, ids: list[int] | None = None,
              done_from: date | None = None, pending_from: date | None = None) -> list[dict[str, Any]]:
    db.execute(text(HORS_CAISSE_DDL))
    rows = db.execute(
        text(EXPENSES_SQL),
        {"compagnie": compagnie, "day": day, "next_day": day + timedelta(days=1), "done": done, "nature": nature, "ids": ids,
         "done_from": done_from or day, "pending_from": pending_from, "excluded": EXCLUDED_COMPANIES},
    ).mappings().all()
    return [_plain(row) for row in rows]


@router.get("/depense")
def expenses_journal(
    compagnie: int | None = Query(default=None, description="Without it, every company"),
    date_journal: date = Query(..., alias="date"),
    nature: str = Query(default="", pattern="^[SR]?$", description="S = sinistres, R = ristournes, empty = both"),
    comptabilises: bool = Query(default=False, description="Also the expenses comptabilisées on that date"),
    journal: bool = Query(default=False, description="The journal of the date: comptabilisées on it, and every one still to comptabiliser"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    # As the journal d'encaissement (and the legacy JOURNAL DE DEPENSE): a dépense not comptabilisée is shown, unticked, on
    # every date from its payment on, until it is ticked and comptabilisée (then only in the journal of that date).
    try:
        items = _expenses(db, compagnie, date_journal, comptabilises, nature or None, pending_from=None)
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    return {"items": items}


class ComptabiliserDepenses(BaseModel):
    compagnie: int
    date: date
    depenses: list[int] = Field(min_length=1, max_length=2000)


@router.post("/depense/comptabiliser")
def post_expenses(payload: ComptabiliserDepenses, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Comptabilise the chosen claim and rebate payments of the company on the journal date."""
    try:
        ids = [line["num_dep"] for line in _expenses(db, payload.compagnie, payload.date, False, None, sorted(set(payload.depenses))) if not line["comptabilise"]]
        if ids:
            db.execute(text(
                'UPDATE dbo."TDepense" SET "Comptabiliser" = \'O\', "Date_Comptabiliser" = :d '
                'WHERE TRIM("Typ_dep") = \'T\' AND num_dep = ANY(CAST(:ids AS int[])) AND COALESCE("Comptabiliser", \'N\') <> \'O\''
            ), {"d": payload.date, "ids": ids})
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"comptabilisees": len(ids)}


class CocheDepense(BaseModel):
    num_dep: int
    coche: bool


class CocheDepenses(BaseModel):
    date: date
    items: list[CocheDepense] = Field(min_length=1, max_length=2000)


@router.put("/depense/coche")
def tick_expenses(payload: CocheDepenses, db: Session = Depends(get_db)) -> dict[str, Any]:
    """A tick in the journal de dépense comptabilises the dépense at once on the journal date (Comptabiliser 'O',
    Date_Comptabiliser = the date); an untick takes a dépense comptabilisée in the half month of that journal (up to the
    date) back out (Comptabiliser 'N', to comptabiliser again)."""
    day = payload.date
    half_start = day.replace(day=1) if day.day <= 15 else day.replace(day=16)
    wanted = {item.num_dep: item.coche for item in payload.items}
    declared: list[int] = []
    withdrawn: list[int] = []
    try:
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('journal:D:' || :j))"), {"j": day.isoformat()})
        for line in _expenses(db, None, day, True, None, sorted(wanted), done_from=half_start):
            number = line["num_dep"]
            if wanted.get(number) and not line["comptabilise"]:
                declared.append(number)
            elif wanted.get(number) is False and line["comptabilise"]:
                withdrawn.append(number)
        if declared:
            db.execute(text(
                """UPDATE dbo."TDepense" SET "Comptabiliser" = 'O', "Date_Comptabiliser" = :d
                   WHERE TRIM("Typ_dep") = 'T' AND num_dep = ANY(CAST(:ids AS int[])) AND COALESCE("Comptabiliser", 'N') <> 'O'"""
            ), {"d": day, "ids": declared})
        if withdrawn:
            db.execute(text(
                """UPDATE dbo."TDepense" SET "Comptabiliser" = 'N', "Date_Comptabiliser" = NULL
                   WHERE TRIM("Typ_dep") = 'T' AND num_dep = ANY(CAST(:ids AS int[]))
                     AND "Date_Comptabiliser" >= :debut AND "Date_Comptabiliser" < :fin"""
            ), {"ids": withdrawn, "debut": half_start, "fin": day + timedelta(days=1)})
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"date": day.isoformat(), "comptabilisees": declared, "retirees": withdrawn}


# ---------------------------------------------------------------------------------------------
# Etat des moins perçus & trop perçus
# ---------------------------------------------------------------------------------------------
# Moins perçu: the small rest of a receipt the agency writes off, a client settlement of type 'R'.
# Trop perçu: what a client paid over the receipts, put on the placeholder receipt 9999999999.
OVERPAID_RECEIPT = "9999999999"

UNDERPAID_SQL = """
WITH pol AS (
    SELECT DISTINCT ON (TRIM(num_int)) TRIM(num_int) AS num_int, TRIM(num_police) AS num_police
    FROM dbo."TPolice" ORDER BY TRIM(num_int), num_police
)
SELECT r.date_reg_cli AS date_mvt, TRIM(r.code_client) AS code_client, TRIM(c.nom_client) AS nom_client,
       pol.num_police, TRIM(d."Num_quitance") AS num_quittance, q.echeance,
       TRIM(q.tc) || COALESCE(SPLIT_PART(TRIM(q."Periode"), '/', 1) || '-' || SPLIT_PART(TRIM(q."Periode"), '/', 2), '') AS tc,
       TRIM(r.code_banque) AS banque, d."Montant" AS montant
FROM dbo."TRegCli" r
JOIN dbo."RDetRegCli" d ON d."Num_reg_cli" = r.num_reg_cli
LEFT JOIN dbo."TQuittance" q ON q.num_quittance = d."Num_quitance"
LEFT JOIN pol ON pol.num_int = TRIM(q.num_int)
LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(r.code_client)
WHERE TRIM(r.type_reg_cli) = 'R' AND r.date_reg_cli >= :debut AND r.date_reg_cli < :fin
ORDER BY r.date_reg_cli, r.num_reg_cli
"""

OVERPAID_SQL = """
SELECT r.date_reg_cli AS date_mvt, TRIM(r.code_client) AS code_client, TRIM(c.nom_client) AS nom_client,
       TRIM(r.code_banque) AS banque, d."Montant" AS montant
FROM dbo."TRegCli" r
JOIN dbo."RDetRegCli" d ON d."Num_reg_cli" = r.num_reg_cli
LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(r.code_client)
WHERE TRIM(d."Num_quitance") = :overpaid AND r.date_reg_cli >= :debut AND r.date_reg_cli < :fin
ORDER BY TRIM(r.code_client), r.date_reg_cli
"""


@router.get("/percus")
def received_gaps(
    debut: date,
    fin: date,
    type: str = Query("moins", pattern="^(moins|trop)$"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Moins perçus (written-off rests) or trop perçus (overpayments) of the client settlements dated debut..fin."""
    if fin < debut:
        raise HTTPException(status_code=422, detail="La date de fin précède la date de début.")
    params = {"debut": debut, "fin": fin + timedelta(days=1), "overpaid": OVERPAID_RECEIPT}
    try:
        rows = db.execute(text(UNDERPAID_SQL if type == "moins" else OVERPAID_SQL), params).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    items = [_plain(row) for row in rows]
    return {"items": items, "total": round(sum(float(row["montant"] or 0) for row in items), 3)}


# ---------------------------------------------------------------------------------------------
# Feuille de caisse over a period
# ---------------------------------------------------------------------------------------------
# Per day of the period, the client settlements of the company's quittances (TRegCli dated that day, one RDetRegCli
# line per quittance paid, the 'R' perçu adjustments included: the legacy JEQ counts them, and the commission of a quittance
# they settle): primes = what the clients paid, and the commission of a
# quittance on the line that settles it (Acompte_Solde 'S'; an acompte carries none). Without dates: every day.
CASH_RECEIPTS_SQL = """
-- The feuille de caisse of a day is what the journal d'encaissement declared that day (as the legacy feuille): the client
-- settlement lines comptabilisées on that date (RDetRegCli.Date_Comptabiliser), whatever the day the client paid.
-- "Valider" on a feuille declares the lines still to declare on its date, so they are counted here too.
WITH lines AS MATERIALIZED (
    SELECT d."Date_Comptabiliser"::date AS jour, TRIM(d."Num_quitance") AS num_quittance, COALESCE(d."Montant", 0) AS montant,
           COALESCE(NULLIF(TRIM(d."Acompte_Solde"), ''), 'S') = 'S' AS settles
    FROM dbo."RDetRegCli" d JOIN dbo."TRegCli" t ON t.num_reg_cli = d."Num_reg_cli"
    WHERE d."Comptabiliser" = 'O' AND d."Date_Comptabiliser" IS NOT NULL
      AND (CAST(:debut AS date) IS NULL OR d."Date_Comptabiliser" >= CAST(:debut AS date))
      AND (CAST(:fin AS date) IS NULL OR d."Date_Comptabiliser" < CAST(:fin AS date) + 1)
),
q AS (
    SELECT DISTINCT ON (TRIM(q.num_quittance)) TRIM(q.num_quittance) AS num_quittance, TRIM(q.num_int) AS num_int,
           COALESCE(q.commission, 0) AS comm
    FROM dbo."TQuittance" q WHERE TRIM(q.num_quittance) IN (SELECT num_quittance FROM lines)
    ORDER BY TRIM(q.num_quittance)
),
pol AS (
    SELECT DISTINCT ON (TRIM(num_int)) TRIM(num_int) AS num_int, code_compagnie
    FROM dbo."TPolice" WHERE TRIM(num_int) IN (SELECT num_int FROM q)
    ORDER BY TRIM(num_int), effet DESC NULLS LAST
)
SELECT l.jour, COUNT(DISTINCT l.num_quittance) AS quittances, ROUND(SUM(l.montant)::numeric, 3) AS primes, 0 AS tq,
       ROUND(SUM(CASE WHEN l.settles THEN q.comm ELSE 0 END)::numeric, 3) AS commission, 0 AS frais
FROM lines l JOIN q ON q.num_quittance = l.num_quittance JOIN pol p ON p.num_int = q.num_int
WHERE p.code_compagnie = :compagnie
GROUP BY l.jour ORDER BY l.jour
"""

CASH_EXPENSES_SQL = """
-- The claims and rebates comptabilisées that day in the journal de dépense (TDepense.Date_Comptabiliser), whatever the
-- day they were paid; "Valider" on a feuille comptabilises the ones still to declare on its date.
WITH pol AS (
    SELECT DISTINCT ON (TRIM(num_police)) TRIM(num_police) AS num_police, code_compagnie
    FROM dbo."TPolice" ORDER BY TRIM(num_police), effet DESC NULLS LAST
), d AS MATERIALIZED (
    SELECT d.num_dep, TRIM(COALESCE(to_jsonb(t)->>'Nat_quit', to_jsonb(t)->>'nat_quit')) AS nature, d."Date_Comptabiliser"::date AS jour, d.date_dep, COALESCE(d.mont_dep, 0) AS montant,
           COALESCE(NULLIF(TRIM(d.sinistre), ''), TRIM(d.num_quittance)) AS numero, TRIM(d.num_quittance) AS num_quittance
    FROM dbo."TDepense" d
    JOIN dbo.ttype_dep t ON TRIM(t.code_type) = TRIM(d.code_type)
    JOIN pol p ON p.num_police = TRIM(d.num_police)
    WHERE p.code_compagnie = :compagnie AND TRIM(d."Typ_dep") = 'T' AND TRIM(COALESCE(to_jsonb(t)->>'Nat_quit', to_jsonb(t)->>'nat_quit')) IN ('S', 'R')
      AND d."Comptabiliser" = 'O' AND d."Date_Comptabiliser" IS NOT NULL
      AND """ + NOT_HORS_CAISSE + """
      AND (CAST(:debut AS date) IS NULL OR d."Date_Comptabiliser" >= CAST(:debut AS date))
      AND (CAST(:fin AS date) IS NULL OR d."Date_Comptabiliser" < CAST(:fin AS date) + 1)
), rebated AS (
    -- D.Com: on a rebate, the commission of the rebated receipt
    SELECT TRIM(q.num_quittance) AS num_quittance, MAX(ABS(COALESCE(q.commission, 0))) AS d_com
    FROM dbo."TQuittance" q WHERE TRIM(q.num_quittance) IN (SELECT num_quittance FROM d WHERE nature = 'R')
    GROUP BY 1
)
SELECT d.num_dep, d.nature, d.jour, d.date_dep, d.montant, d.numero,
       CASE WHEN d.nature = 'R' THEN COALESCE(r.d_com, 0) ELSE 0 END AS d_com
FROM d LEFT JOIN rebated r ON r.num_quittance = d.num_quittance
ORDER BY d.jour, d.date_dep, d.num_dep
"""


@router.get("/feuille")
def cash_sheet(
    compagnie: int = Query(...),
    debut: date | None = Query(default=None, description="Empty with fin: every day"),
    fin: date | None = None,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """The client settlements of each day of the period (primes paid, commission of the quittances settled) and the
    claims and rebates paid in it. The feuille of one journal day (the 15th or the end of the month) is, as the legacy
    one, the journal of that day: what is declared on it and what "Valider" will declare on it (everything paid by then and
    still to declare, as the legacy JEQ; the dépenses of its half month still to comptabiliser)."""
    if debut and fin and fin < debut:
        raise HTTPException(status_code=422, detail="La date de fin précède la date de début.")
    params = {"compagnie": compagnie, "debut": debut, "fin": fin}
    _ensure_validated(db)
    try:
        # The legacy tables have no statistics-friendly keys (TRIM joins): the planner underestimates them and picks
        # nested loops (minutes over all dates). Hash joins only, for this read-only transaction.
        db.execute(text("SET LOCAL enable_nestloop = off"))
        journals = [_plain(row) for row in db.execute(text(CASH_RECEIPTS_SQL), params).mappings().all()]
        # only the dépenses comptabilisées (ticked in the journal de dépense or when paid): one left unticked is not counted
        expenses = [_plain(row) for row in db.execute(text(CASH_EXPENSES_SQL), params).mappings().all()]
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    finally:
        db.rollback()  # ends the transaction, and with it the SET LOCAL
    return {"journaux": journals, "depenses": expenses}


# The "Détails" of the feuille de caisse of a company on a day: the solde and the montant à déclarer may be rounded by
# the user, by at most one dinar each way, with a remarque; the adjusted values are kept per company and day.
ADJUSTMENT_DDL = """
CREATE TABLE IF NOT EXISTS dbo."TFeuilleCaisseAjust" (
    code_compagnie integer NOT NULL,
    jour date NOT NULL,
    solde_calcule numeric(14, 3) NOT NULL,
    solde numeric(14, 3) NOT NULL,
    a_declarer_calcule numeric(14, 3) NOT NULL,
    a_declarer numeric(14, 3) NOT NULL,
    remarque varchar(200),
    update_user varchar(50),
    update_date timestamp NOT NULL DEFAULT now(),
    PRIMARY KEY (code_compagnie, jour)
)
"""
# the RS / commissions may be modified as well (null on the older adjustments: the computed RS)
ADJUSTMENT_RS_DDL = (
    'ALTER TABLE dbo."TFeuilleCaisseAjust" ADD COLUMN IF NOT EXISTS rs_calcule numeric(14, 3), '
    "ADD COLUMN IF NOT EXISTS rs numeric(14, 3)"
)


def _adjustment_table(db: Session) -> None:
    db.execute(text(ADJUSTMENT_DDL))
    db.execute(text(ADJUSTMENT_RS_DDL))


def _adjustment(db: Session, compagnie: int, jour: date) -> dict[str, Any] | None:
    _adjustment_table(db)
    row = db.execute(
        text('SELECT * FROM dbo."TFeuilleCaisseAjust" WHERE code_compagnie = :c AND jour = :j'), {"c": compagnie, "j": jour},
    ).mappings().first()
    return _plain(row) if row else None


@router.get("/feuille/ajustement")
def cash_adjustment(compagnie: int, jour: date, db: Session = Depends(get_db)) -> dict[str, Any]:
    """The solde and montant à déclarer kept for the feuille of a company on a day (null: the computed ones)."""
    try:
        found = _adjustment(db, compagnie, jour)
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"ajustement": found}


class AdjustmentIn(BaseModel):
    compagnie: int
    jour: date
    solde_calcule: float
    solde: float
    a_declarer_calcule: float
    a_declarer: float
    rs_calcule: float | None = None
    rs: float | None = None
    remarque: str | None = Field(default=None, max_length=200)


@router.put("/feuille/ajustement")
def save_cash_adjustment(payload: AdjustmentIn, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Keeps the solde, montant à déclarer and RS / commissions of the feuille as modified by the user (no limit around the computed
    values); a remarque is required when one of them differs. Back to the computed values: the adjustment is removed."""
    remarque = (payload.remarque or "").strip()
    rs_calcule = payload.rs_calcule
    rs = payload.rs if payload.rs is not None else rs_calcule
    changed = (abs(payload.solde - payload.solde_calcule) > 0.0005 or abs(payload.a_declarer - payload.a_declarer_calcule) > 0.0005
               or (rs_calcule is not None and rs is not None and abs(rs - rs_calcule) > 0.0005))
    if changed and not remarque:
        raise HTTPException(status_code=422, detail="Indiquez une remarque pour expliquer la modification.")
    key = {"c": payload.compagnie, "j": payload.jour}
    try:
        _adjustment_table(db)
        db.execute(text('DELETE FROM dbo."TFeuilleCaisseAjust" WHERE code_compagnie = :c AND jour = :j'), key)
        if changed:
            db.execute(
                text(
                    'INSERT INTO dbo."TFeuilleCaisseAjust" (code_compagnie, jour, solde_calcule, solde, a_declarer_calcule, a_declarer, '
                    'rs_calcule, rs, remarque, update_user) VALUES (:c, :j, :sc, :s, :ac, :a, :rc, :rs, :r, :u)'
                ),
                {**key, "sc": round(payload.solde_calcule, 3), "s": round(payload.solde, 3), "ac": round(payload.a_declarer_calcule, 3),
                 "a": round(payload.a_declarer, 3), "rc": None if rs_calcule is None else round(rs_calcule, 3),
                 "rs": None if rs is None else round(rs, 3), "r": remarque, "u": str(user.get("sub", ""))[:50]},
            )
        found = _adjustment(db, payload.compagnie, payload.jour)
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"ajustement": found}


# ---------------------------------------------------------------------------------------------
# Opérations journalières (production)
# ---------------------------------------------------------------------------------------------
# As the legacy report: the history lines (TMouchard) "Ajout / Modification / Suppression Police N° x" (or Quittance)
# dated in the period, one per day, movement and record, with the record as it is now.
PRODUCTION_MOVES = r"""
SELECT DISTINCT dmvt::date AS date_mvt, TRIM("Mvt") AS mvt, substring(design FROM 'N°\s*(\S+)') AS numero
FROM dbo."TMouchard"
WHERE dmvt >= :debut AND dmvt < :fin AND TRIM("Mvt") IN ('Ajout', 'Modification', 'Suppresion', 'Suppression', 'Annulation')
  AND design ~* :pattern
"""
PRODUCTION_SQL = {
    "police": f"""
WITH m AS ({PRODUCTION_MOVES})
SELECT m.date_mvt, m.mvt, m.numero AS num_int, TRIM(p.num_police) AS num_police, TRIM(p.code_client) AS code_client,
       TRIM(c.nom_client) AS nom_client, TRIM(p.echeance) AS echeance, UPPER(TRIM(p.etat)) AS etat, TRIM(p.risque) AS risque
FROM m
LEFT JOIN LATERAL (SELECT * FROM dbo."TPolice" p WHERE TRIM(p.num_int) = m.numero ORDER BY p.effet DESC NULLS LAST LIMIT 1) p ON TRUE
LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(p.code_client)
ORDER BY m.date_mvt, m.numero, m.mvt
""",
    # The legacy software logs a quittance under the number typed at its entry: often the série of the printed form
    # ("Ajout Quittance N° 341173"), the quittance itself being numbered 20261104400741 with "SERIE 341173" in its
    # observation. The quittance is found by its number, else by that série in an observation (the one entered nearest
    # the movement when two have it); not found: only the logged number, with trouvee false.
    "quittance": f"""
WITH m AS ({PRODUCTION_MOVES}),
-- the numbers written in the observations (SERIE 341173, SERIE N 323223, ...)
tok AS MATERIALIZED (
    SELECT DISTINCT TRIM(q.num_quittance) AS nq, t[1] AS tk
    FROM dbo."TQuittance" q, regexp_matches(q.observation, '([0-9][0-9.]*[0-9])', 'g') AS t
    WHERE q.observation ~ '[0-9]{{4}}'
),
link AS (
    SELECT numero, numero AS nq, 0 AS rang FROM m
    UNION
    SELECT m.numero, tok.nq, 1 FROM m JOIN tok ON tok.tk = m.numero WHERE m.numero ~ '^[0-9][0-9.]{{3,}}$'
),
cand AS MATERIALIZED (
    SELECT q.*, TRIM(q.num_quittance) AS nq FROM dbo."TQuittance" q WHERE TRIM(q.num_quittance) IN (SELECT nq FROM link)
)
SELECT DISTINCT ON (m.date_mvt, m.numero, m.mvt)
       m.date_mvt, m.mvt, COALESCE(q.nq, m.numero) AS num_quittance, CASE WHEN q.nq <> m.numero THEN m.numero END AS serie,
       q.nq IS NOT NULL AS trouvee, TRIM(q.num_int) AS num_int, TRIM(q.code_client) AS code_client,
       TRIM(c.nom_client) AS nom_client, q.echeance, TRIM(q.tc) AS tc, TRIM(q."Periode") AS periode,
       TRIM(q.type_quittance) AS type_quittance, q.prime_total
FROM m
LEFT JOIN link l ON l.numero = m.numero
LEFT JOIN cand q ON q.nq = l.nq
LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(q.code_client)
ORDER BY m.date_mvt, m.numero, m.mvt, q.nq IS NULL, l.rang,
         ABS(COALESCE(q.date_saisie, q."Date_M", q.date_emission)::date - m.date_mvt) NULLS LAST
""",
}
PRODUCTION_PATTERNS = {"police": r"^\s*\S+\s+Police\s+N°", "quittance": r"^\s*\S+\s+Quittance\s+N°"}


@router.get("/production")
def daily_production(
    debut: date,
    fin: date,
    type: str = Query("police", pattern="^(police|quittance)$"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Opérations journalières: the policies (or quittances) added, modified or deleted between debut and fin."""
    if fin < debut:
        raise HTTPException(status_code=422, detail="La date de fin précède la date de début.")
    try:
        rows = db.execute(
            text(PRODUCTION_SQL[type]), {"debut": debut, "fin": fin + timedelta(days=1), "pattern": PRODUCTION_PATTERNS[type]},
        ).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    items = [{**_plain(row), "mvt": "Suppression" if row["mvt"] == "Suppresion" else row["mvt"]} for row in rows]
    return {"items": items}


# ---------------------------------------------------------------------------------------------
# Opérations journalières (financières)
# ---------------------------------------------------------------------------------------------
# Technique: the client payments of the period (TRegCli with a piece, one line per quittance paid, Opé R) and the
# technical payments (TDepense 'T': claims, rebates, experts; Opé D). Divers: the sorties diverses (TDepense 'S', Opé D),
# the frais généraux (TDepense 'D' W.J and 'F' M.J, Opé D, as the legacy état: 10093 RS+FOPROLOS…) and the entrées
# diverses (TDepense 'E', Opé R).
FINANCIAL_SQL = {
    "technique": """
SELECT 'R' AS ope, r.date_reg_cli::date AS date_op, r.num_reg_cli AS numero, d."Num_Recu" AS ligne,
       TRIM(r.code_client) AS code_client, TRIM(c.nom_client) AS nom_client, TRIM(q.num_int) AS num_police, q.echeance,
       -- T12/2026, C11/2026: the terme or the comptant of which month (a comptant not validated yet has no period: C)
       -- a quittance the app saved without T/C is a comptant one (it showed nothing); a comptant not validated: just "C"
       -- (user decision 28/12/2026: no « (non validée) », the column stays narrow)
       CASE WHEN q.num_quittance IS NULL THEN NULL ELSE
         COALESCE(NULLIF(TRIM(q.tc), ''), CASE WHEN UPPER(COALESCE(TRIM(q.type_quittance), '')) <> 'R' THEN 'C' ELSE '' END)
         || COALESCE(NULLIF(TRIM(q."Periode"), ''), '')
       END AS tc,
       q.montant_quittance AS prime, d."Montant" AS reglement,
       CASE WHEN ROW_NUMBER() OVER (PARTITION BY r.num_reg_cli ORDER BY d."Num_Recu") = 1 THEN r.mont_reg_cli END AS total,
       TRIM(r.num_piece) AS num_cheq,
       -- the date of the pièce; a règlement without a pièce in TPiece (espèces…): the day it was paid
       COALESCE(p.datep, r.date_reg_cli)::date AS date_cheq, TRIM(r.code_banque) AS compte,
       NULL AS sin_rist,
       -- a prime paid into the account of another company, as the legacy: "LLOYD VERSÉ GAT" (company of the quittance,
       -- then the company of the account)
       CASE WHEN kq.nom IS NOT NULL AND kb.nom IS NOT NULL AND kq.nom <> kb.nom THEN kq.nom || ' VERSÉ ' || kb.nom END AS beneficiaire
FROM dbo."TRegCli" r
JOIN dbo."RDetRegCli" d ON d."Num_reg_cli" = r.num_reg_cli
LEFT JOIN dbo."TQuittance" q ON TRIM(q.num_quittance) = TRIM(d."Num_quitance")
LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(r.code_client)
LEFT JOIN LATERAL (SELECT TRIM(k.nom_compagnie) AS nom FROM dbo."TPolice" po JOIN dbo."TCompagnie" k ON k.code_compagnie = po.code_compagnie
                   WHERE TRIM(po.num_int) = TRIM(q.num_int) LIMIT 1) kq ON TRUE
LEFT JOIN LATERAL (SELECT TRIM(k.nom_compagnie) AS nom FROM dbo."TBanque" b JOIN dbo."TCompagnie" k ON k.code_compagnie = b."Code_Compagnie"
                   WHERE TRIM(b.code_banque) = TRIM(r.code_banque) LIMIT 1) kb ON TRUE
LEFT JOIN LATERAL (SELECT datep FROM dbo."TPiece" p WHERE TRIM(p.nump) = TRIM(r.num_piece) ORDER BY (TRIM(p.code_client) = TRIM(r.code_client)) DESC LIMIT 1) p ON TRUE
-- the moins perçus (règlements of type 'R', no pièce) included, as the legacy état: they are in its total recette
WHERE r.date_reg_cli >= :debut AND r.date_reg_cli < :fin
UNION ALL
SELECT 'D', d.date_dep::date, d.num_dep, 0, TRIM(d.code_client), TRIM(c.nom_client), TRIM(d.num_police), NULL, NULL,
       NULL, d.mont_dep, NULL, TRIM(d.num_cheq), d.date_cheq::date, TRIM(d.code_banque),
       COALESCE(NULLIF(TRIM(d.sinistre), ''), NULLIF(TRIM(d.num_quittance), '')), TRIM(d.objet_dep)
FROM dbo."TDepense" d
LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(d.code_client)
WHERE TRIM(d."Typ_dep") = 'T' AND d.date_dep >= :debut AND d.date_dep < :fin
ORDER BY date_op, ope, numero, ligne
""",
    "divers": """
SELECT CASE WHEN TRIM(d."Typ_dep") = 'E' THEN 'R' ELSE 'D' END AS ope, d.date_dep::date AS date_op, d.num_dep AS numero,
       d.mont_dep AS reglement, TRIM(d.num_cheq) AS num_cheq, d.date_cheq::date AS date_cheq, TRIM(d.code_banque) AS compte,
       TRIM(d.objet_dep) AS beneficiaire
FROM dbo."TDepense" d
WHERE TRIM(d."Typ_dep") IN ('S', 'E', 'D', 'F') AND d.date_dep >= :debut AND d.date_dep < :fin
ORDER BY date_op, ope, numero
""",
}


@router.get("/financier")
def daily_financial(
    debut: date,
    fin: date,
    type: str = Query("technique", pattern="^(technique|divers)$"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Opérations journalières financières between debut and fin, with the totals of the recettes (R) and dépenses (D)."""
    if fin < debut:
        raise HTTPException(status_code=422, detail="La date de fin précède la date de début.")
    try:
        rows = db.execute(text(FINANCIAL_SQL[type]), {"debut": debut, "fin": fin + timedelta(days=1)}).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    items = [_plain(row) for row in rows]
    total = lambda ope: round(sum(float(row["reglement"] or 0) for row in items if row["ope"] == ope), 3)  # noqa: E731
    return {"items": items, "total_recette": total("R"), "total_depense": total("D")}


# ---------------------------------------------------------------------------------------------
# Etat des comptes client
# ---------------------------------------------------------------------------------------------
# Per client, for the quittances due between two dates (or all of them, the returned ones left out): the primes, the ristournes (quittances of type R),
# what the client paid on them (montant - solde of the quittance: many are settled without a RDetRegCli line), what is
# still to pay (solde), the commissions, and the claims paid to the client in the period (TDepense 'T'
# of nature S). Optional filters: one company, one client, one police; état: tous, comptabilisé, en instance, ristournes.
# The client's agency, as in the État des impayés: the one it is « rattaché » to in its file, else Hammamet when the ville
# of its address is Hammamet / Mrezga, else Tunis.
AGENCE_CLIENT_SQL = (f"COALESCE(NULLIF(LOWER(TRIM(c.agence_rattachement)), ''), CASE WHEN COALESCE(CASE WHEN {FIRST_ADDRESS} "
                     "THEN TRIM(c.ville) ELSE TRIM(c.ville_b) END, '') ~* :ville_hammamet THEN 'hammamet' ELSE 'tunis' END)")
ACCOUNTS_SQL = """
WITH pol AS MATERIALIZED (  -- the policies of the company / the police asked for (none asked: not used)
    SELECT TRIM(num_int) AS num_int, TRIM(num_police) AS num_police FROM dbo."TPolice"
    WHERE (CAST(:compagnie AS int) IS NOT NULL OR CAST(:police AS text) IS NOT NULL)
      AND (CAST(:compagnie AS int) IS NULL OR code_compagnie = CAST(:compagnie AS int))
      AND (CAST(:police AS text) IS NULL OR TRIM(num_int) = CAST(:police AS text) OR TRIM(num_police) = CAST(:police AS text))
),
ag AS MATERIALIZED (  -- the clients of the agency asked for (none asked: not used)
    SELECT DISTINCT TRIM(c.code_client) AS code_client FROM dbo."TClient" c
    WHERE CAST(:agence AS text) IS NOT NULL AND __AGENCE_SQL__ = CAST(:agence AS text)
),
q AS MATERIALIZED (
    SELECT q.num_quittance, TRIM(q.code_client) AS code_client, TRIM(COALESCE(q.type_quittance, '')) = 'R' AS ristourne,
           -- the prime is prime_total, as the legacy ImpComptesClient: montant_quittance adds the transport / timbre /
           -- attestation fees (3 TND on many: DUSE ADRIANO 854,751 and not 857,751); the règlement stays montant - solde
           COALESCE(q.prime_total, q.montant_quittance, 0) AS prime_total, COALESCE(q.commission, 0) AS commission,
           COALESCE(q.montant_quittance, 0) AS montant, GREATEST(COALESCE(q.solde_quittance, 0), 0) AS solde
    FROM dbo."TQuittance" q
    WHERE COALESCE(q.annule, 'N') <> 'O'
      AND q."Date_Retour" IS NULL  -- a quittance returned to the company is no longer the client's
      -- as the legacy ImpComptesClient: a prime by its échéance, a ristourne by its date d'émission (a ristourne issued
      -- in 2025 that falls due in 2026 is not one of 2026: total 74 609,459 for 2026, as the legacy)
      AND (CAST(:debut AS date) IS NULL OR (
            CASE WHEN TRIM(COALESCE(q.type_quittance, '')) = 'R' THEN COALESCE(q.date_emission, q.echeance) ELSE q.echeance END >= CAST(:debut AS date)
        AND CASE WHEN TRIM(COALESCE(q.type_quittance, '')) = 'R' THEN COALESCE(q.date_emission, q.echeance) ELSE q.echeance END < CAST(:fin AS date)))
      AND (CAST(:client AS text) IS NULL OR TRIM(q.code_client) = CAST(:client AS text))
      AND (CAST(:agence AS text) IS NULL OR TRIM(q.code_client) IN (SELECT code_client FROM ag))
      AND (CAST(:compagnie AS int) IS NULL AND CAST(:police AS text) IS NULL OR TRIM(q.num_int) IN (SELECT num_int FROM pol))
      AND CASE CAST(:etat AS text)
            WHEN 'comptabilise' THEN COALESCE(q."Comptabiliser", 'N') = 'O'
            WHEN 'instance' THEN COALESCE(q."Comptabiliser", 'N') <> 'O'
            WHEN 'ristourne' THEN TRIM(COALESCE(q.type_quittance, '')) = 'R'
            ELSE TRUE END
),
quit AS (
    SELECT q.code_client,
           SUM(q.prime_total) FILTER (WHERE NOT q.ristourne) AS prime,
           -- a ristourne is money given back: negative, and so is its commission (stored positive in TQuittance)
           -ABS(SUM(q.prime_total) FILTER (WHERE q.ristourne)) AS ristourne,
           SUM(GREATEST(q.montant - q.solde, 0)) FILTER (WHERE NOT q.ristourne) AS reglement,
           SUM(q.solde) FILTER (WHERE NOT q.ristourne) AS reste,
           SUM(CASE WHEN q.ristourne THEN -ABS(q.commission) ELSE q.commission END) AS commission
    FROM q
    GROUP BY 1
),
sin AS (
    SELECT TRIM(d.code_client) AS code_client, SUM(d.mont_dep) AS sinistre
    FROM dbo."TDepense" d JOIN dbo.ttype_dep t ON TRIM(t.code_type) = TRIM(d.code_type)
    WHERE TRIM(d."Typ_dep") = 'T' AND TRIM(COALESCE(to_jsonb(t)->>'Nat_quit', to_jsonb(t)->>'nat_quit')) = 'S' AND CAST(:etat AS text) <> 'ristourne'
      AND (CAST(:debut AS date) IS NULL OR (d.date_dep >= CAST(:debut AS date) AND d.date_dep < CAST(:fin AS date)))
      AND (CAST(:client AS text) IS NULL OR TRIM(d.code_client) = CAST(:client AS text))
      AND (CAST(:agence AS text) IS NULL OR TRIM(d.code_client) IN (SELECT code_client FROM ag))
      AND (CAST(:compagnie AS int) IS NULL AND CAST(:police AS text) IS NULL OR TRIM(d.num_police) IN (SELECT num_police FROM pol))
      AND CASE CAST(:etat AS text)
            WHEN 'comptabilise' THEN COALESCE(d."Comptabiliser", 'N') = 'O'
            WHEN 'instance' THEN COALESCE(d."Comptabiliser", 'N') <> 'O'
            ELSE TRUE END
    GROUP BY 1
)
SELECT COALESCE(quit.code_client, sin.code_client) AS code_client,
       (SELECT TRIM(c.nom_client) FROM dbo."TClient" c WHERE TRIM(c.code_client) = COALESCE(quit.code_client, sin.code_client) LIMIT 1) AS nom_client,
       ROUND(COALESCE(quit.prime, 0)::numeric, 3) AS prime, ROUND(COALESCE(quit.ristourne, 0)::numeric, 3) AS ristourne,
       ROUND(COALESCE(sin.sinistre, 0)::numeric, 3) AS sinistre, ROUND(COALESCE(quit.reglement, 0)::numeric, 3) AS reglement,
       ROUND(COALESCE(quit.reste, 0)::numeric, 3) AS reste, ROUND(COALESCE(quit.commission, 0)::numeric, 3) AS commission
FROM quit FULL JOIN sin ON sin.code_client = quit.code_client
-- as the legacy ImpComptesClient: by commission, the largest first (the ristournes, negative, last), then by code client
ORDER BY ROUND(COALESCE(quit.commission, 0)::numeric, 3) DESC,
         CASE WHEN COALESCE(quit.code_client, sin.code_client) ~ '^[0-9]+$' THEN CAST(COALESCE(quit.code_client, sin.code_client) AS bigint) END NULLS LAST, 1
"""
ACCOUNTS_SQL = ACCOUNTS_SQL.replace("__AGENCE_SQL__", AGENCE_CLIENT_SQL)
ACCOUNT_TOTALS = ("prime", "ristourne", "sinistre", "reglement", "reste", "commission")

# The detail (what an employee sees): every quittance of the same selection, with its company, échéance, police and
# prime; the ristournes only when they are asked for.
ACCOUNT_LINES_SQL = """
WITH pol AS MATERIALIZED (
    SELECT TRIM(num_int) AS num_int, TRIM(num_police) AS num_police FROM dbo."TPolice"
    WHERE (CAST(:compagnie AS int) IS NOT NULL OR CAST(:police AS text) IS NOT NULL)
      AND (CAST(:compagnie AS int) IS NULL OR code_compagnie = CAST(:compagnie AS int))
      AND (CAST(:police AS text) IS NULL OR TRIM(num_int) = CAST(:police AS text) OR TRIM(num_police) = CAST(:police AS text))
),
ag AS MATERIALIZED (  -- the clients of the agency asked for (none asked: not used)
    SELECT DISTINCT TRIM(c.code_client) AS code_client FROM dbo."TClient" c
    WHERE CAST(:agence AS text) IS NOT NULL AND __AGENCE_SQL__ = CAST(:agence AS text)
),
q AS MATERIALIZED (
    SELECT TRIM(q.code_client) AS code_client, q.echeance::date AS echeance, TRIM(q.num_int) AS num_int,
           TRIM(q.num_quittance) AS num_quittance,
           -- a ristourne (type R, stored positive) is negative
           CASE WHEN TRIM(COALESCE(q.type_quittance, '')) = 'R' THEN -ABS(COALESCE(q.prime_total, q.montant_quittance, 0)) ELSE COALESCE(q.prime_total, q.montant_quittance, 0) END AS prime,
           -- what the client settled on it and what is still to pay (none for a ristourne)
           CASE WHEN TRIM(COALESCE(q.type_quittance, '')) = 'R' THEN 0 ELSE GREATEST(COALESCE(q.montant_quittance, 0) - GREATEST(COALESCE(q.solde_quittance, 0), 0), 0) END AS regle,
           CASE WHEN TRIM(COALESCE(q.type_quittance, '')) = 'R' THEN 0 ELSE GREATEST(COALESCE(q.solde_quittance, 0), 0) END AS reste
    FROM dbo."TQuittance" q
    WHERE COALESCE(q.annule, 'N') <> 'O'
      AND q."Date_Retour" IS NULL
      -- as the legacy ImpComptesClient: a prime by its échéance, a ristourne by its date d'émission (a ristourne issued
      -- in 2025 that falls due in 2026 is not one of 2026: total 74 609,459 for 2026, as the legacy)
      AND (CAST(:debut AS date) IS NULL OR (
            CASE WHEN TRIM(COALESCE(q.type_quittance, '')) = 'R' THEN COALESCE(q.date_emission, q.echeance) ELSE q.echeance END >= CAST(:debut AS date)
        AND CASE WHEN TRIM(COALESCE(q.type_quittance, '')) = 'R' THEN COALESCE(q.date_emission, q.echeance) ELSE q.echeance END < CAST(:fin AS date)))
      AND (CAST(:client AS text) IS NULL OR TRIM(q.code_client) = CAST(:client AS text))
      AND (CAST(:agence AS text) IS NULL OR TRIM(q.code_client) IN (SELECT code_client FROM ag))
      AND (CAST(:compagnie AS int) IS NULL AND CAST(:police AS text) IS NULL OR TRIM(q.num_int) IN (SELECT num_int FROM pol))
      AND (TRIM(COALESCE(q.type_quittance, '')) = 'R') = (CAST(:etat AS text) = 'ristourne')
      AND CASE CAST(:etat AS text)
            WHEN 'comptabilise' THEN COALESCE(q."Comptabiliser", 'N') = 'O'
            WHEN 'instance' THEN COALESCE(q."Comptabiliser", 'N') <> 'O'
            ELSE TRUE END
),
p AS (
    SELECT DISTINCT ON (TRIM(num_int)) TRIM(num_int) AS num_int, TRIM(num_police) AS num_police, code_compagnie
    FROM dbo."TPolice" WHERE TRIM(num_int) IN (SELECT num_int FROM q)
    ORDER BY TRIM(num_int), effet DESC NULLS LAST
)
SELECT q.code_client,
       (SELECT TRIM(c.nom_client) FROM dbo."TClient" c WHERE TRIM(c.code_client) = q.code_client LIMIT 1) AS nom_client,
       p.code_compagnie, (SELECT TRIM(k.nom_compagnie) FROM dbo."TCompagnie" k WHERE k.code_compagnie = p.code_compagnie) AS nom_compagnie,
       q.echeance, COALESCE(p.num_police, q.num_int) AS num_police, q.num_quittance, ROUND(q.prime::numeric, 3) AS prime,
       ROUND(q.regle::numeric, 3) AS regle, ROUND(q.reste::numeric, 3) AS reste
FROM q LEFT JOIN p ON p.num_int = q.num_int
ORDER BY CASE WHEN q.code_client ~ '^[0-9]+$' THEN CAST(q.code_client AS bigint) END NULLS LAST, q.code_client,
         nom_compagnie NULLS LAST, q.echeance, q.num_quittance
""".replace("__AGENCE_SQL__", AGENCE_CLIENT_SQL)


@router.get("/comptes-clients")
def client_accounts(
    debut: date | None = None,
    fin: date | None = None,
    code_compagnie: int | None = None,
    code_client: str | None = Query(default=None, max_length=20),
    police: str | None = Query(default=None, max_length=30),
    etat: str = Query("tous", pattern="^(tous|comptabilise|instance|ristourne)$"),
    presentation: str = Query("synthese", pattern="^(synthese|detail)$"),
    agence: str = Query("tous", pattern="^(tous|tunis|hammamet)$"),
    user: dict[str, Any] = Depends(require_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Etat des comptes client. Administrator: one line per client with its primes, ristournes, sinistres, règlements
    and commissions (or the detail). Any other user: the detail only, client by client and company by company, the
    quittances and their primes (no commission), as in the legacy software."""
    if not is_admin(user):
        presentation = "detail"
    if (debut is None) != (fin is None):
        raise HTTPException(status_code=422, detail="Donnez la date de début et la date de fin.")
    if debut and fin and fin < debut:
        raise HTTPException(status_code=422, detail="La date de fin précède la date de début.")
    params = {
        "debut": debut, "fin": fin + timedelta(days=1) if fin else None, "compagnie": code_compagnie,
        "client": (code_client or "").strip() or None, "police": (police or "").strip() or None, "etat": etat,
        "agence": None if agence == "tous" else agence, "ville_hammamet": HAMMAMET_VILLE_SQL,
    }
    try:
        ensure_contact_columns(db)  # agence_rattachement, read by the agency filter
        rows = db.execute(text(ACCOUNT_LINES_SQL if presentation == "detail" else ACCOUNTS_SQL), params).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    items = [_plain(row) for row in rows]
    if presentation == "detail":
        return {"presentation": "detail", "lines": items, "total": round(sum(float(row["prime"] or 0) for row in items), 3),
                "total_regle": round(sum(float(row["regle"] or 0) for row in items), 3),
                "total_reste": round(sum(float(row["reste"] or 0) for row in items), 3)}
    return {"presentation": "synthese", "items": items, "totals": {key: round(sum(float(row[key] or 0) for row in items), 3) for key in ACCOUNT_TOTALS}}


# ---------------------------------------------------------------------------------------------
# Etat de la recette technique
# ---------------------------------------------------------------------------------------------
# The client payments of the period (TRegCli, except the rests settled without a piece, type R), one line per quittance
# paid (RDetRegCli), with the company of the quittance's policy and the feuille de caisse (JEQ) that declared it.
RECETTE_SQL = """
SELECT r.date_reg_cli::date AS date_reg, r.num_reg_cli, d."Num_Recu" AS num_recu, TRIM(r.type_reg_cli) AS type_reg, TRIM(r.num_piece) AS num_piece,
       TRIM(r.code_banque) AS banque, TRIM(r.code_client) AS code_client, TRIM(c.nom_client) AS nom_client,
       TRIM(q.num_int) AS num_int, TRIM(p.num_police) AS num_police, TRIM(d."Num_quitance") AS num_quittance, q.echeance::date AS echeance,
       p.code_compagnie, TRIM(cp.nom_compagnie) AS nom_compagnie, d."Montant" AS montant,
       COALESCE(d."Comptabiliser", 'N') = 'O' AS comptabilise, d."Date_Comptabiliser"::date AS date_comptabilise
FROM dbo."TRegCli" r
JOIN dbo."RDetRegCli" d ON d."Num_reg_cli" = r.num_reg_cli
LEFT JOIN dbo."TQuittance" q ON q.num_quittance = d."Num_quitance"
LEFT JOIN LATERAL (SELECT num_police, code_compagnie FROM dbo."TPolice" p WHERE TRIM(p.num_int) = TRIM(q.num_int) LIMIT 1) p ON TRUE
LEFT JOIN dbo."TCompagnie" cp ON cp.code_compagnie = p.code_compagnie
LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(r.code_client)
WHERE r.date_reg_cli >= :debut AND r.date_reg_cli < :fin AND COALESCE(TRIM(r.type_reg_cli), '') <> 'R'
  AND (CAST(:compagnie AS int) IS NULL OR p.code_compagnie = CAST(:compagnie AS int))
ORDER BY r.date_reg_cli, r.num_reg_cli, d."Num_Recu"
"""


@router.get("/recette")
def recette_technique(debut: date, fin: date, code_compagnie: int | None = None, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Etat de la recette technique between debut and fin (optionally of one company); the grouping is done by the page."""
    if fin < debut:
        raise HTTPException(status_code=422, detail="La date de fin précède la date de début.")
    try:
        rows = db.execute(text(RECETTE_SQL), {"debut": debut, "fin": fin + timedelta(days=1), "compagnie": code_compagnie}).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    items = [_plain(row) for row in rows]
    return {"items": items, "total": round(sum(float(row["montant"] or 0) for row in items), 3)}


# ---------------------------------------------------------------------------------------------
# Retour des quittances
# ---------------------------------------------------------------------------------------------
# The quittances of a type (T/C) and period, of one company or all; ticking « Retour » gives them back to the company:
# TQuittance "Date_Retour" is set (as the legacy software did), unticking clears it. With `retournees`, as the legacy:
# the quittances of the period that are returned, whatever the day they were returned (11/2026 returned on 31/10/2026).
RETURNS_SQL = """
SELECT TRIM(q.num_int) AS num_police, TRIM(q.code_client) AS code_client, TRIM(c.nom_client) AS nom_client, q.echeance::date AS echeance,
       TRIM(q.num_quittance) AS num_quittance, q.prime_net, q.commission, q.prime_total, q.solde_quittance, q."Date_Retour" AS date_retour,
       TRIM(q."Periode") AS periode, TRIM(k.nom_compagnie) AS nom_compagnie
FROM dbo."TQuittance" q
JOIN dbo."TPolice" p ON TRIM(p.num_int) = TRIM(q.num_int)
JOIN dbo."TCompagnie" k ON k.code_compagnie = p.code_compagnie
LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(q.code_client)
WHERE q.tc = :tc AND TRIM(COALESCE(q.type_quittance, '')) <> 'R'
  AND (CAST(:compagnie AS integer) IS NULL OR p.code_compagnie = CAST(:compagnie AS integer))
  AND UPPER(TRIM(k.nom_compagnie)) <> ALL(:excluded)
  AND TRIM(q."Periode") = :periode AND (NOT :retournees OR q."Date_Retour" IS NOT NULL)
ORDER BY CASE WHEN :retournees THEN q."Date_Retour" END, q.echeance, TRIM(q.num_quittance)
"""
# Companies the agency does not return quittances to (as in Réception comptant, Gestion des quittances, Etat du terme).
RETURN_EXCLUDED = ["STAR", "SALIM", "MAE", "EL AMANA TAKAFUL", "EUROP ASSISTANCE", "EUROPE ASSISTANCE"]


@router.get("/retours")
def quittance_returns(
    code_compagnie: int | None = None,
    periode: str = Query(pattern=r"^[0-9]{2}/[0-9]{4}$"),
    tc: str = Query("C", pattern="^[TC]$"),
    retournees: bool = False,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Quittances of a type and period (every company without code_compagnie) with their return date; with retournees,
    those returned during the period's month."""
    month, year = int(periode[:2]), int(periode[3:])
    if not 1 <= month <= 12:
        raise HTTPException(status_code=422, detail="Période invalide.")
    debut = date(year, month, 1)
    fin = date(year + month // 12, month % 12 + 1, 1)
    try:
        rows = db.execute(
            text(RETURNS_SQL),
            {"compagnie": code_compagnie, "tc": tc, "periode": periode, "retournees": retournees, "debut": debut, "fin": fin,
             "excluded": RETURN_EXCLUDED},
        ).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    return {"items": [_plain(row) for row in rows]}


class ReturnIn(BaseModel):
    num_quittance: str = Field(min_length=1, max_length=15)
    num_police: str = Field(min_length=1, max_length=20)
    retour: bool


@router.put("/retours/quittance")
def set_quittance_return(payload: ReturnIn, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Returns a quittance to the company (Date_Retour = now) or takes the return back (Date_Retour emptied)."""
    keys = {"q": payload.num_quittance.strip(), "n": payload.num_police.strip()}
    try:
        result = db.execute(
            text(
                'UPDATE dbo."TQuittance" SET "Date_Retour" = CASE WHEN :retour THEN LOCALTIMESTAMP(0) END, "Update_User" = :u, "Update_Date" = now() '
                'WHERE TRIM(num_quittance) = :q AND TRIM(num_int) = :n AND ("Date_Retour" IS NULL) = :retour'
            ),
            {**keys, "retour": payload.retour, "u": str(user.get("sub", ""))[:20]},
        )
        if result.rowcount != 1:
            db.rollback()
            state = "déjà retournée" if payload.retour else "pas retournée"
            raise HTTPException(status_code=409, detail=f"La quittance N° {payload.num_quittance} est {state} : rechargez la liste.")
        returned = db.execute(text('SELECT "Date_Retour" FROM dbo."TQuittance" WHERE TRIM(num_quittance) = :q AND TRIM(num_int) = :n'), keys).scalar()
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"num_quittance": keys["q"], "date_retour": returned.isoformat() if returned else None}


# ---------------------------------------------------------------------------------------------
# Etat du terme
# ---------------------------------------------------------------------------------------------
# The policies en cours (etat AN) whose terme falls in the month, as the legacy "Etat de terme du mois": the month of
# their échéance ("dd/mm"), or for a policy paid by months (Unite M, durée 3 or 6) every durée months from it (01/09
# by 3 months: September, December, March, June). A policy with an expiration date is temporary.
# Its branche: TPolice.code_branche often holds the start of the police number ("001", "252") rather than a TBranche
# code, or nothing. So, within the company: the exact code, else its first two characters, else the branche name
# that the risque starts with (the longest, "CHAMEL M1+M5" is CHAMEL). None of them: no branche.
TERM_SQL = """
WITH p AS (
    SELECT TRIM(p.num_police) AS num_police, TRIM(p.code_client) AS code_client, TRIM(p.echeance) AS echeance,
           UPPER(TRIM(p."Unite")) AS unite, p.duree, UPPER(COALESCE(TRIM(p."TousRisque"), '')) = 'O' AS tous_risque,
           UPPER(TRIM(p.etat)) AS etat, p.expiration, p.code_compagnie, NULLIF(TRIM(p.code_branche), '') AS code_branche,
           UPPER(TRIM(p.risque)) AS risque,
           CAST(SUBSTRING(TRIM(p.echeance) FROM '^[0-9]{1,2}[/-]([0-9]{1,2})') AS integer) AS mois_echeance
    FROM dbo."TPolice" p
    WHERE UPPER(TRIM(p.etat)) IN ('AN', 'RV')
      AND (CAST(:compagnie AS integer) IS NULL OR p.code_compagnie = CAST(:compagnie AS integer))
)
SELECT p.num_police, p.code_client, TRIM(c.nom_client) AS nom_client, p.echeance, p.unite, p.duree, p.tous_risque, p.etat,
       p.expiration, TRIM(k.nom_compagnie) AS nom_compagnie,
       COALESCE(
           (SELECT NULLIF(TRIM(b.nom_branche), '') FROM dbo."TBranche" b
            WHERE b.code_compagnie = p.code_compagnie AND TRIM(b.code_branche) = p.code_branche LIMIT 1),
           (SELECT NULLIF(TRIM(b.nom_branche), '') FROM dbo."TBranche" b
            WHERE b.code_compagnie = p.code_compagnie AND TRIM(b.code_branche) = LEFT(p.code_branche, 2) LIMIT 1),
           (SELECT NULLIF(TRIM(b.nom_branche), '') FROM dbo."TBranche" b
            WHERE b.code_compagnie = p.code_compagnie AND LEFT(p.risque, LENGTH(TRIM(b.nom_branche))) = UPPER(TRIM(b.nom_branche))
            ORDER BY LENGTH(TRIM(b.nom_branche)) DESC LIMIT 1)
       ) AS nom_branche,
       CAST(EXTRACT(YEAR FROM c."DateNaissance") AS integer) AS annee_naissance
FROM p
LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = p.code_client
JOIN dbo."TCompagnie" k ON k.code_compagnie = p.code_compagnie
WHERE p.mois_echeance BETWEEN 1 AND 12
  AND UPPER(TRIM(k.nom_compagnie)) <> ALL(:excluded)
  AND (p.mois_echeance = :mois
       OR (p.unite = 'M' AND p.duree BETWEEN 1 AND 11 AND MOD(:mois - p.mois_echeance + 12, p.duree) = 0))
  -- the agency of the client (Tunis / Hammamet): the one it is rattaché to, else by its ville, as the other états
  AND (CAST(:agence AS text) IS NULL OR __AGENCE_SQL__ = CAST(:agence AS text))
ORDER BY p.num_police
""".replace("__AGENCE_SQL__", AGENCE_CLIENT_SQL)


@router.get("/terme")
def term_statement(
    mois: int = Query(..., ge=1, le=12),
    code_compagnie: int | None = None,
    agence: str = Query("tous", pattern="^(tous|tunis|hammamet)$"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        ensure_contact_columns(db)  # agence_rattachement, read by the agency filter
        rows = db.execute(text(TERM_SQL), {"mois": mois, "compagnie": code_compagnie, "excluded": RETURN_EXCLUDED,
                                           "agence": None if agence == "tous" else agence, "ville_hammamet": HAMMAMET_VILLE_SQL}).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    items = [{**_plain(row), "temporaire": row["expiration"] is not None} for row in rows]
    return {"items": items}


# ---------------------------------------------------------------------------------------------
# Etat détaillé des comptes (bank accounts of the agency)
# ---------------------------------------------------------------------------------------------
# The movements of an agency account (TBanque) between two dates, as the legacy "Etat détaillé des comptes":
#   crédit: the client settlements paid into it (TRegCli.code_banque; neither ristourne 'R' nor fictive ones), and the
#           entrées diverses (TDepense 'E');
#   débit:  every other payment made from it (TDepense: technique 'T' — claims, rebates, experts —, frais généraux 'D',
#           sorties diverses 'S', …).
# Solde: the account's opening balance (credit_ini − debit_ini at date_ini) plus the credits less the debits since then.
BANK_MOVES_SQL = """
SELECT 'C' AS sens, r.date_reg_cli::date AS date_mvt, 'R' || r.num_reg_cli AS id, TRIM(r.num_piece) AS reference,
       TRIM(r.type_reg_cli) AS mode, r.mont_reg_cli AS montant, TRIM(r.code_client) AS code_client, TRIM(c.nom_client) AS nom_client,
       'Règlement client' AS libelle
FROM dbo."TRegCli" r
LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(r.code_client)
WHERE TRIM(r.code_banque) = :banque AND r.date_reg_cli >= :debut AND r.date_reg_cli < :fin
  AND COALESCE(TRIM(r.type_reg_cli), '') <> 'R' AND COALESCE(TRIM(r."Fectif"), 'N') <> 'O' AND COALESCE(r.mont_reg_cli, 0) <> 0
UNION ALL
SELECT CASE WHEN TRIM(d."Typ_dep") = 'E' THEN 'C' ELSE 'D' END, d.date_dep::date, 'D' || TRIM(d."Typ_dep") || d.num_dep,
       TRIM(d.num_cheq), TRIM(d.mod_dep), d.mont_dep, TRIM(d.code_client), TRIM(c.nom_client),
       COALESCE(NULLIF(TRIM(d.objet_dep), ''),
                CASE TRIM(d."Typ_dep") WHEN 'T' THEN 'Dépense technique' WHEN 'D' THEN 'Frais généraux'
                     WHEN 'S' THEN 'Sortie diverse' WHEN 'E' THEN 'Entrée diverse' ELSE 'Dépense' END)
FROM dbo."TDepense" d
LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(d.code_client)
WHERE TRIM(d.code_banque) = :banque AND d.date_dep >= :debut AND d.date_dep < :fin AND COALESCE(d.mont_dep, 0) <> 0
ORDER BY date_mvt, sens DESC, id
"""

BANK_TOTALS_SQL = """
SELECT COALESCE(SUM(montant) FILTER (WHERE sens = 'C'), 0) AS credit, COALESCE(SUM(montant) FILTER (WHERE sens = 'D'), 0) AS debit
FROM (""" + BANK_MOVES_SQL.split("ORDER BY")[0] + """) m
"""


@router.get("/comptes-banque/banques")
def bank_accounts(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    """The agency accounts, those in use first. The frais généraux accounts (FGX: Type_Dep 'D' W.J, 'F' M.J) are not
    listed: they have their own état, in the Frais généraux module."""
    try:
        rows = db.execute(text(
            'SELECT TRIM(code_banque) AS code_banque, TRIM(nom_banque) AS nom_banque, TRIM(num_compte_b) AS num_compte, '
            'COALESCE("Archive", FALSE) AS archive FROM dbo."TBanque" '
            "WHERE COALESCE(TRIM(\"Type_Dep\"), '') NOT IN ('D', 'F') ORDER BY COALESCE(\"Archive\", FALSE), code_banque"
        )).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    return [_plain(row) for row in rows]


@router.get("/comptes-banque")
def bank_statement(
    code_banque: str = Query(..., min_length=1, max_length=15),
    debut: date = Query(...),
    fin: date = Query(...),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Etat détaillé des comptes: the opening balance at debut, the movements of debut..fin, and the closing balance."""
    if fin < debut:
        raise HTTPException(status_code=422, detail="La date de fin précède la date de début.")
    banque = code_banque.strip()
    try:
        account = db.execute(text(
            'SELECT TRIM(code_banque) AS code_banque, TRIM(nom_banque) AS nom_banque, TRIM(num_compte_b) AS num_compte, '
            'COALESCE(credit_ini, 0) - COALESCE(debit_ini, 0) AS solde_initial, date_ini FROM dbo."TBanque" WHERE TRIM(code_banque) = :b'
        ), {"b": banque}).mappings().first()
        if account is None:
            raise HTTPException(status_code=404, detail=f"Compte {banque} introuvable.")
        start = account["date_ini"].date() if account["date_ini"] else date(1900, 1, 1)
        before = db.execute(text(BANK_TOTALS_SQL), {"banque": banque, "debut": start, "fin": debut}).mappings().one() if debut > start else {"credit": 0, "debit": 0}
        rows = db.execute(text(BANK_MOVES_SQL), {"banque": banque, "debut": max(debut, start), "fin": fin + timedelta(days=1)}).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    solde = round(float(account["solde_initial"] or 0) + float(before["credit"] or 0) - float(before["debit"] or 0), 3)
    depart = solde
    items = []
    for row in rows:
        amount = float(row["montant"] or 0)
        solde = round(solde + (amount if row["sens"] == "C" else -amount), 3)
        items.append({**_plain(row), "montant": round(amount, 3), "solde": solde})
    credit = round(sum(item["montant"] for item in items if item["sens"] == "C"), 3)
    debit = round(sum(item["montant"] for item in items if item["sens"] == "D"), 3)
    return {
        "banque": {key: account[key] for key in ("code_banque", "nom_banque", "num_compte")},
        "solde_depart": depart, "total_credit": credit, "total_debit": debit, "solde_final": solde, "items": items,
    }


# ---------------------------------------------------------------------------------------------
# Etat des dépenses techniques
# ---------------------------------------------------------------------------------------------
# The technical payments (TDepense 'T': claims, rebates, experts) of a company's policies dated in a month, as the legacy
# "ETAT DES DEPENSES TECHNIQUES" (ImpDepTech). Its Observation column gives the feuille de caisse the payment went into:
# the day it was comptabilisé (Journal de dépense), or "en instance" while it is not.
TECH_EXPENSES_SQL = """
WITH d AS MATERIALIZED (
    SELECT d.*, TRIM(t.libelle) AS libelle, TRIM(COALESCE(to_jsonb(t)->>'Nat_quit', to_jsonb(t)->>'nat_quit')) AS nature
    FROM dbo."TDepense" d JOIN dbo.ttype_dep t ON TRIM(t.code_type) = TRIM(d.code_type)
    WHERE TRIM(d."Typ_dep") = 'T'
      -- as the legacy (joined to its client): a dépense saved without a code client is not listed (orphan legacy lines,
      -- e.g. 10611, the duplicate of 10614 on the same chèque, and 9037)
      AND COALESCE(TRIM(d.code_client), '') <> ''
      -- the month asked for, or (non_comptabilisees) every dépense not comptabilisée yet, whatever its date
      AND (CAST(:debut AS date) IS NULL OR (d.date_dep >= :debut AND d.date_dep < :fin))
      AND (NOT :pending OR COALESCE(d."Comptabiliser", 'N') <> 'O')
),
pol AS (
    SELECT DISTINCT ON (TRIM(num_police)) TRIM(num_police) AS num_police, code_compagnie
    FROM dbo."TPolice" WHERE TRIM(num_police) IN (SELECT TRIM(num_police) FROM d)
    ORDER BY TRIM(num_police), effet DESC NULLS LAST
)
SELECT d.num_dep, d.date_dep::date AS date_dep, TRIM(d.num_police) AS num_police, TRIM(d.code_client) AS code_client,
       (SELECT TRIM(c.nom_client) FROM dbo."TClient" c WHERE TRIM(c.code_client) = TRIM(d.code_client) LIMIT 1) AS assure,
       p.code_compagnie, (SELECT TRIM(k.nom_compagnie) FROM dbo."TCompagnie" k WHERE k.code_compagnie = p.code_compagnie) AS nom_compagnie,
       d.libelle, d.nature, ROUND(COALESCE(d.mont_dep, 0)::numeric, 3) AS montant, TRIM(d.num_cheq) AS num_cheq,
       TRIM(d.code_banque) AS banque, NULLIF(TRIM(d.sinistre), '') AS sinistre,
       COALESCE(d."Comptabiliser", 'N') = 'O' AS comptabilise, d."Date_Comptabiliser"::date AS date_feuille
FROM d JOIN pol p ON p.num_police = TRIM(d.num_police)
WHERE p.code_compagnie = ANY(CAST(:compagnies AS int[]))
ORDER BY nom_compagnie, d.date_dep, d.num_dep
"""


@router.get("/depenses-techniques")
def technical_expenses(
    compagnie: int | None = Query(default=None),
    # several companies at once: "9,2,4" (the companies ticked)
    compagnies: str = Query(default="", pattern=r"^(\d+(,\d+)*)?$"),
    mois: str = Query(default="", pattern=r"^(|\d{4}-\d{2})$", description="AAAA-MM"),
    # every dépense not comptabilisée yet, whatever its date (then no month)
    non_comptabilisees: bool = False,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    codes = [int(code) for code in compagnies.split(",") if code] or ([compagnie] if compagnie is not None else [])
    if not codes:
        raise HTTPException(status_code=422, detail="Choisissez au moins une compagnie.")
    debut = fin = None
    if not non_comptabilisees:
        if not mois:
            raise HTTPException(status_code=422, detail="Choisissez le mois.")
        year, month = (int(part) for part in mois.split("-"))
        if not 1 <= month <= 12:
            raise HTTPException(status_code=422, detail="Mois invalide.")
        debut = date(year, month, 1)
        fin = date(year + month // 12, month % 12 + 1, 1)
    try:
        db.execute(text("SET LOCAL enable_nestloop = off"))  # same planner issue as the feuille de caisse
        items = [_plain(row) for row in db.execute(text(TECH_EXPENSES_SQL), {
            "compagnies": codes, "debut": debut, "fin": fin, "pending": non_comptabilisees,
        }).mappings().all()]
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    finally:
        db.rollback()
    return {"items": items, "total": round(sum(float(row["montant"] or 0) for row in items), 3)}


# ---------------------------------------------------------------------------------------------
# Validation of the feuille de caisse
# ---------------------------------------------------------------------------------------------

def _cash_validation(db: Session, compagnie: int, jour: date) -> dict[str, Any] | None:
    row = db.execute(text('SELECT * FROM dbo."TFeuilleCaisseValide" WHERE code_compagnie = :c AND jour = :j'), {"c": compagnie, "j": jour}).mappings().first()
    if not row:
        return None
    item = _plain(row)
    item["date_saisie"] = row["date_saisie"].isoformat(timespec="minutes") if row["date_saisie"] else None
    return item


@router.get("/feuille/validation")
def cash_validation(compagnie: int, jour: date, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Whether the feuille de caisse of the company on the day is validated (by whom, when, what it declared)."""
    _ensure_validated(db)
    try:
        return {"validation": _cash_validation(db, compagnie, jour)}
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc


class ValiderFeuille(BaseModel):
    compagnie: int
    jour: date
    # The lines chosen in the journal d'encaissement / de dépense; null: every line still to declare.
    quittances: list[str] | None = Field(default=None, max_length=5000)
    depenses: list[int] | None = Field(default=None, max_length=5000)
    # the agency bank account of the company (TBanque) and the N° of the cheques the feuille is paid with (num_cheque:
    # one, as before; num_cheques: several); virement: paid (also) by an ordre de virement, then no cheque is required
    code_banque: str = Field(min_length=1, max_length=15)
    num_cheque: str = Field(default="", max_length=30)
    num_cheques: list[str] = Field(default_factory=list, max_length=10)
    virement: bool = False


COMPANY_ACCOUNTS_SQL = """
SELECT TRIM(code_banque) AS code_banque, TRIM(nom_banque) AS nom_banque, TRIM(num_compte_b) AS num_compte
FROM dbo."TBanque"
WHERE TRIM(CAST("Code_Compagnie" AS text)) = :c AND NOT COALESCE("Archive", FALSE)
ORDER BY (TRIM(COALESCE("Type_Dep", '')) = 'T') DESC, code_banque
"""


@router.get("/feuille/banques")
def cash_sheet_accounts(compagnie: int, db: Session = Depends(get_db)) -> dict[str, Any]:
    """The agency bank accounts of the company (not archived, technique first), offered when its feuille is validated."""
    try:
        rows = db.execute(text(COMPANY_ACCOUNTS_SQL), {"c": str(compagnie)}).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    finally:
        db.rollback()
    return {"items": [_plain(row) for row in rows]}


@router.post("/feuille/valider")
def validate_cash_sheet(payload: ValiderFeuille, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Validates the feuille de caisse of the company on the day: the encaissements paid by then and not declared yet (a
    quittance paid in full, or its new acomptes) and the claim and rebate payments not comptabilisées yet are declared on
    that day, and the feuille is kept as validated (once per company and day)."""
    _ensure_validated(db)
    name = str(user.get("sub", ""))[:50]
    jour = payload.jour
    code_banque = payload.code_banque.strip()
    cheques = list(dict.fromkeys(n.strip() for n in [payload.num_cheque, *payload.num_cheques] if n and n.strip()))
    if any(len(n) > 30 for n in cheques):
        raise HTTPException(status_code=422, detail="Un N° de chèque a au plus 30 caractères.")
    num_cheque = ", ".join(cheques)
    if not code_banque or (not cheques and not payload.virement):
        raise HTTPException(status_code=422, detail="Choisissez le compte bancaire et saisissez le N° du chèque (ou cochez Virement).")
    try:
        accounts = {row["code_banque"] for row in db.execute(text(COMPANY_ACCOUNTS_SQL), {"c": str(payload.compagnie)}).mappings().all()}
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    if code_banque not in accounts:
        raise HTTPException(status_code=422, detail="Ce compte bancaire n'est pas un compte de cette compagnie.")
    try:
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('feuille:' || :c || ':' || :j))"), {"c": str(payload.compagnie), "j": jour.isoformat()})
        if _cash_validation(db, payload.compagnie, jour):
            raise HTTPException(status_code=409, detail=f"La feuille de caisse du {jour.strftime('%d/%m/%Y')} de cette compagnie est déjà validée.")
        numbers = sorted({n.strip() for n in payload.quittances if n.strip()}) if payload.quittances is not None else None
        # The encaissements are declared by their tick in the journal d'encaissement (its « Montant à déclarer », the
        # feuille's encaissements): « Valider » declares only quittances named explicitly, never every one still to declare.
        receipts = [] if not numbers or not _is_period_end(jour) else [
            line for line in _receipts(db, payload.compagnie, jour, False, numbers, regles=True)
            if not line["comptabilise"] and not line["hors_journal"]
        ]
        # As the legacy software: everything paid by then and still to declare (the feuille shows the same lines).
        for line in receipts:
            _declare_receipt(db, line, jour, name)
        withdrawn: list[str] = []
        ids = sorted(set(payload.depenses)) if payload.depenses is not None else None
        # only the dépenses chosen in a journal (named explicitly): « Valider » never comptabilises one left unticked
        expenses = [] if not ids or not _is_period_end(jour) else [
            line for line in _expenses(db, payload.compagnie, jour, False, None, ids, pending_from=_pending_start(jour)) if not line["comptabilise"]]
        if expenses:
            expense_ids = [line["num_dep"] for line in expenses]
            db.execute(text(
                'UPDATE dbo."TDepense" SET "Comptabiliser" = \'O\', "Date_Comptabiliser" = :d '
                'WHERE TRIM("Typ_dep") = \'T\' AND num_dep = ANY(CAST(:ids AS int[])) AND COALESCE("Comptabiliser", \'N\') <> \'O\''
            ), {"d": jour, "ids": expense_ids})
            for num_dep in expense_ids:
                db.execute(text(
                    'INSERT INTO dbo."TDepenseValide" (num_dep, jour, utilisateur, date_saisie) '
                    "VALUES (:n, :j, :u, now() AT TIME ZONE 'Africa/Tunis') ON CONFLICT DO NOTHING"
                ), {"n": num_dep, "j": jour, "u": name})
        # the feuille validated: everything declared on the day once validated (the figures the feuille shows)
        sheet = {"compagnie": payload.compagnie, "debut": jour, "fin": jour}
        db.execute(text("SET LOCAL enable_nestloop = off"))
        day_receipts = db.execute(text(CASH_RECEIPTS_SQL), sheet).mappings().all()
        day_expenses = db.execute(text(CASH_EXPENSES_SQL), sheet).mappings().all()
        db.execute(text(
            'INSERT INTO dbo."TFeuilleCaisseValide" (code_compagnie, jour, quittances, encaissements, depenses, montant_depenses, utilisateur, date_saisie, '
            'code_banque, num_cheque, virement) '
            "VALUES (:c, :j, :q, :e, :n, :m, :u, now() AT TIME ZONE 'Africa/Tunis', :b, :ch, :v)"
        ), {"c": payload.compagnie, "j": jour, "q": sum(int(row["quittances"] or 0) for row in day_receipts),
            "e": round(sum(float(row["primes"] or 0) for row in day_receipts), 3),
            "n": len(day_expenses), "m": round(sum(float(row["montant"] or 0) for row in day_expenses), 3), "u": name,
            "b": code_banque, "ch": num_cheque or None, "v": payload.virement})
        validation = _cash_validation(db, payload.compagnie, jour)
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"validation": validation, "retirees": len(withdrawn)}


# the validations taken back by the administrator: what was validated, by whom it was taken back and when
UNVALIDATED_DDL = """
CREATE TABLE IF NOT EXISTS dbo."TFeuilleCaisseDevalide" (
    id serial PRIMARY KEY,
    code_compagnie integer NOT NULL,
    jour date NOT NULL,
    validation jsonb NOT NULL,
    utilisateur varchar(50),
    date_saisie timestamp NOT NULL DEFAULT now()
)
"""


class DevaliderFeuille(BaseModel):
    compagnie: int
    jour: date


@router.post("/feuille/devalider")
def unvalidate_cash_sheet(payload: DevaliderFeuille, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """The administrator takes back the validation of the feuille de caisse of the company on the day, so it can be
    validated again (another account, cheques or virement). Only the validation is removed (kept in
    dbo."TFeuilleCaisseDevalide"): the encaissements and dépenses declared stay declared (their ticks in the journals)."""
    if not is_admin(user):
        raise HTTPException(status_code=403, detail="Seul l'administrateur peut annuler la validation d'une feuille de caisse.")
    _ensure_validated(db)
    name = str(user.get("sub", ""))[:50]
    try:
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('feuille:' || :c || ':' || :j))"), {"c": str(payload.compagnie), "j": payload.jour.isoformat()})
        found = _cash_validation(db, payload.compagnie, payload.jour)
        if not found:
            raise HTTPException(status_code=404, detail="Cette feuille de caisse n'est pas validée.")
        db.execute(text(UNVALIDATED_DDL))
        db.execute(text(
            'INSERT INTO dbo."TFeuilleCaisseDevalide" (code_compagnie, jour, validation, utilisateur, date_saisie) '
            "VALUES (:c, :j, CAST(:v AS jsonb), :u, now() AT TIME ZONE 'Africa/Tunis')"),
            {"c": payload.compagnie, "j": payload.jour, "v": json.dumps(found, default=str), "u": name})
        db.execute(text('DELETE FROM dbo."TFeuilleCaisseValide" WHERE code_compagnie = :c AND jour = :j'), {"c": payload.compagnie, "j": payload.jour})
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"validation": None}


# ---------------------------------------------------------------------------------------------
# The journals of the half months (1st-15th, 16th-end of the month), listed one line each, and their validation
# ---------------------------------------------------------------------------------------------
# A journal (encaissement or dépense) of the date D (the 15th or the last day of the month) holds what was declared in its
# half month, and what was paid in it and is still to declare. "Valider" declares those on D: they are then in the
# feuille de caisse of D (which counts what is declared on its date).
JOURNAL_VALIDATED_DDL = """
CREATE TABLE IF NOT EXISTS dbo."TJournalValide" (
    id serial PRIMARY KEY,
    type_journal char(1) NOT NULL,
    jour date NOT NULL,
    code_compagnie integer,
    lignes integer NOT NULL,
    montant numeric(14, 3) NOT NULL,
    retirees integer NOT NULL DEFAULT 0,
    utilisateur varchar(50),
    date_saisie timestamp NOT NULL
)
"""

# The journals listed: the 15th / end of month ones (per0), and each other date lines were declared on (the legacy software
# also declared on the 14th, the 30th...: a journal of its own, debut = jour). A line declared is in the journal of its
# Date_Comptabiliser, as in the legacy JEQ; one still to declare in the half month journal of its latest payment.
PERIODS_PER = """per AS (
    SELECT debut, jour FROM per0
    UNION SELECT DISTINCT jour_ref, jour_ref FROM kept WHERE declared AND jour_ref NOT IN (SELECT jour FROM per0)
)"""
PERIODS_JOIN = "(k.declared AND k.jour_ref = per.jour) OR (NOT k.declared AND per.debut < per.jour AND k.jour_ref BETWEEN per.debut AND per.jour)"

RECEIPT_PERIODS_SQL = """
WITH per0 AS (SELECT * FROM unnest(CAST(:starts AS date[]), CAST(:ends AS date[])) AS p(debut, jour)),
lines AS MATERIALIZED (
    -- still to declare: a quittance is in every journal from its first payment still to declare on (with all of
    -- them), until it is ticked / declared; declared: only in the journal of its Date_Comptabiliser
    SELECT TRIM(d."Num_quitance") AS num_quittance, COALESCE(d."Montant", 0) AS montant, d."Comptabiliser" = 'O' AS declared,
           CASE WHEN d."Comptabiliser" = 'O' THEN d."Date_Comptabiliser"::date
                ELSE (MIN(t.date_reg_cli) FILTER (WHERE d."Comptabiliser" IS DISTINCT FROM 'O') OVER (PARTITION BY TRIM(d."Num_quitance")))::date END AS jour_ref
    FROM dbo."RDetRegCli" d JOIN dbo."TRegCli" t ON t.num_reg_cli = d."Num_reg_cli"
    WHERE COALESCE(d."Montant", 0) > 0.0005
      AND ((d."Comptabiliser" = 'O' AND d."Date_Comptabiliser" >= :first AND d."Date_Comptabiliser" < CAST(:last AS date) + 1)
           OR (TRIM(d."Comptabiliser") = 'N' AND d."Date_Comptabiliser" IS NULL AND t.date_reg_cli < CAST(:last AS date) + 1
               AND t.date_reg_cli >= date_trunc('year', CAST(:first AS date)) - INTERVAL '1 year'))
),
q AS (
    SELECT DISTINCT ON (TRIM(q.num_quittance)) TRIM(q.num_quittance) AS num_quittance, TRIM(q.num_int) AS num_int,
           COALESCE(q.solde_quittance, 0) <= 0.0005 AS soldee
    FROM dbo."TQuittance" q
    WHERE TRIM(q.num_quittance) IN (SELECT num_quittance FROM lines) AND COALESCE(NULLIF(TRIM(q.type_quittance), ''), 'P') = 'P' AND COALESCE(q.annule, 'N') <> 'O'
    ORDER BY TRIM(q.num_quittance)
),
pol AS (
    SELECT DISTINCT ON (TRIM(num_int)) TRIM(num_int) AS num_int, code_compagnie
    FROM dbo."TPolice" WHERE TRIM(num_int) IN (SELECT num_int FROM q)
    ORDER BY TRIM(num_int), effet DESC NULLS LAST
),
-- to declare: at least 100 millimes paid on the quittance
small AS (SELECT num_quittance FROM lines WHERE NOT declared GROUP BY 1 HAVING SUM(montant) < 0.0995),
kept AS (
    SELECT l.* FROM lines l JOIN q ON q.num_quittance = l.num_quittance JOIN pol p ON p.num_int = q.num_int
    JOIN dbo."TCompagnie" k ON k.code_compagnie = p.code_compagnie
    WHERE (CAST(:compagnie AS integer) IS NULL OR p.code_compagnie = CAST(:compagnie AS integer))
      AND UPPER(TRIM(k.nom_compagnie)) <> ALL(:excluded)
      -- as the legacy JEQ: what is declared on the date, and the quittances fully paid still to declare (an acompte
      -- still to declare is not in a journal until it is declared)
      AND (l.declared OR (q.soldee AND l.num_quittance NOT IN (SELECT num_quittance FROM small)))
),
{per}
SELECT per.jour, per.debut,
       COUNT(DISTINCT k.num_quittance) FILTER (WHERE k.declared) AS declarees,
       COALESCE(ROUND(SUM(k.montant) FILTER (WHERE k.declared)::numeric, 3), 0) AS montant_declare,
       COUNT(DISTINCT k.num_quittance) FILTER (WHERE NOT k.declared) AS a_declarer,
       COALESCE(ROUND(SUM(k.montant) FILTER (WHERE NOT k.declared)::numeric, 3), 0) AS montant_a_declarer
FROM per LEFT JOIN kept k ON {join}
GROUP BY per.jour, per.debut
UNION ALL
-- (the receipts still to declare are in every journal: none is left to an older one)
SELECT NULL, NULL, 0, 0, 0, 0
ORDER BY 1 DESC NULLS LAST
"""
RECEIPT_PERIODS_JOIN = "(k.declared AND k.jour_ref = per.jour) OR (NOT k.declared AND k.jour_ref <= per.jour)"
RECEIPT_PERIODS_SQL = RECEIPT_PERIODS_SQL.replace("{per}", PERIODS_PER).replace("{join}", RECEIPT_PERIODS_JOIN)

EXPENSE_PERIODS_SQL = """
WITH per0 AS (SELECT * FROM unnest(CAST(:starts AS date[]), CAST(:ends AS date[])) AS p(debut, jour)),
pol AS (
    SELECT DISTINCT ON (TRIM(num_police)) TRIM(num_police) AS num_police, code_compagnie
    FROM dbo."TPolice" ORDER BY TRIM(num_police), effet DESC NULLS LAST
),
kept AS MATERIALIZED (
    SELECT d.num_dep, COALESCE(d.mont_dep, 0) AS montant, d."Comptabiliser" = 'O' AS declared,
           CASE WHEN d."Comptabiliser" = 'O' THEN d."Date_Comptabiliser"::date ELSE d.date_dep::date END AS jour_ref
    FROM dbo."TDepense" d
    LEFT JOIN dbo.ttype_dep t ON TRIM(t.code_type) = TRIM(d.code_type)
    JOIN pol p ON p.num_police = TRIM(d.num_police)
    JOIN dbo."TCompagnie" k ON k.code_compagnie = p.code_compagnie
    WHERE TRIM(d."Typ_dep") = 'T'
      -- as the legacy (joined to its client): a dépense saved without a code client is not listed (orphan legacy lines,
      -- e.g. 10611, the duplicate of 10614 on the same chèque, and 9037)
      AND COALESCE(TRIM(d.code_client), '') <> ''
      AND """ + NOT_HORS_CAISSE + """
      AND (CAST(:nature AS text) IS NULL OR TRIM(COALESCE(to_jsonb(t)->>'Nat_quit', to_jsonb(t)->>'nat_quit')) = CAST(:nature AS text))
      AND (CAST(:compagnie AS integer) IS NULL OR p.code_compagnie = CAST(:compagnie AS integer))
      AND UPPER(TRIM(k.nom_compagnie)) <> ALL(:excluded)
      AND ((d."Comptabiliser" = 'O' AND d."Date_Comptabiliser" >= :first AND d."Date_Comptabiliser" < CAST(:last AS date) + 1)
           OR (TRIM(d."Comptabiliser") = 'N' AND d."Date_Comptabiliser" IS NULL AND d.date_dep < CAST(:last AS date) + 1))
),
{per}
SELECT per.jour, per.debut,
       COUNT(k.num_dep) FILTER (WHERE k.declared) AS declarees,
       COALESCE(ROUND(SUM(k.montant) FILTER (WHERE k.declared)::numeric, 3), 0) AS montant_declare,
       COUNT(k.num_dep) FILTER (WHERE NOT k.declared) AS a_declarer,
       COALESCE(ROUND(SUM(k.montant) FILTER (WHERE NOT k.declared)::numeric, 3), 0) AS montant_a_declarer
FROM per LEFT JOIN kept k ON {join}
GROUP BY per.jour, per.debut
UNION ALL
SELECT NULL, NULL, 0, 0, COUNT(k.num_dep), COALESCE(ROUND(SUM(k.montant)::numeric, 3), 0)
FROM kept k WHERE NOT k.declared AND k.jour_ref < :first
ORDER BY 1 DESC NULLS LAST
"""


EXPENSE_PERIODS_SQL = EXPENSE_PERIODS_SQL.replace("{per}", PERIODS_PER).replace("{join}", PERIODS_JOIN)


def _journal_days(last: date, count: int) -> list[date]:
    """The journal dates (15th, last day of the month) from the one of `last` back, `count` of them."""
    def end_of(day: date) -> date:
        return (day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    day = last.replace(day=15) if last.day <= 15 else end_of(last)
    days = []
    for _ in range(count):
        days.append(day)
        day = day.replace(day=1) - timedelta(days=1) if day.day == 15 else day.replace(day=15)
    return days


def _journal_validations(db: Session, kind: str, compagnie: int | None, days: list[date]) -> dict[str, dict[str, Any]]:
    rows = db.execute(text(
        'SELECT DISTINCT ON (jour) jour, lignes, montant, retirees, utilisateur, date_saisie FROM dbo."TJournalValide" '
        'WHERE type_journal = :t AND jour = ANY(CAST(:days AS date[])) AND code_compagnie IS NOT DISTINCT FROM CAST(:c AS integer) '
        'ORDER BY jour, date_saisie DESC'
    ), {"t": kind, "days": days, "c": compagnie}).mappings().all()
    out = {}
    for row in rows:
        item = _plain(row)
        item["date_saisie"] = row["date_saisie"].isoformat(timespec="minutes") if row["date_saisie"] else None
        out[row["jour"].isoformat()] = item
    # a journal is "Validé" once its feuille de caisse is validated (module "Feuille de caisse"): the feuille of the
    # company, or, for every company, any feuille of that day
    sheets = db.execute(text(
        'SELECT DISTINCT ON (jour) jour, utilisateur, date_saisie FROM dbo."TFeuilleCaisseValide" '
        'WHERE jour = ANY(CAST(:days AS date[])) AND (CAST(:c AS integer) IS NULL OR code_compagnie = CAST(:c AS integer)) '
        'ORDER BY jour, date_saisie DESC'
    ), {"days": days, "c": compagnie}).mappings().all()
    for row in sheets:
        key = row["jour"].isoformat()
        if key not in out:
            out[key] = {"utilisateur": row["utilisateur"],
                        "date_saisie": row["date_saisie"].isoformat(timespec="minutes") if row["date_saisie"] else None}
    return out


def _ensure_journal_validated(db: Session) -> None:
    _ensure_validated(db)
    db.execute(text(JOURNAL_VALIDATED_DDL))
    db.commit()


@router.get("/periodes")
def journal_periods(
    type_journal: str = Query(..., alias="type", pattern="^(encaissement|depense)$"),
    date_journal: date = Query(..., alias="date", description="The most recent journal listed is the one of this date"),
    compagnie: int | None = Query(default=None, description="Without it, every company"),
    nature: str = Query(default="", pattern="^[SR]?$"),
    nombre: int = Query(default=12, ge=1, le=48),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """One line per journal of the half months, from the one of the date back: declared in it, still to declare (paid in
    it), and its last validation."""
    _ensure_journal_validated(db)
    days = _journal_days(date_journal, nombre)
    starts = [_period_start(day) for day in days]
    params = {"starts": starts, "ends": days, "first": starts[-1], "last": days[0], "compagnie": compagnie, "excluded": EXCLUDED_COMPANIES}
    kind = "E" if type_journal == "encaissement" else "D"
    try:
        db.execute(text("SET LOCAL enable_nestloop = off"))
        if kind == "E":
            rows = db.execute(text(RECEIPT_PERIODS_SQL), params).mappings().all()
        else:
            rows = db.execute(text(EXPENSE_PERIODS_SQL), {**params, "nature": nature or None}).mappings().all()
        validations = _journal_validations(db, kind, compagnie, sorted({row["jour"] for row in rows if row["jour"]}))
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    finally:
        db.rollback()
    items, older = [], None
    for row in rows:
        item = _plain(row)
        if row["jour"] is None:
            older = {"a_declarer": item["a_declarer"], "montant_a_declarer": item["montant_a_declarer"], "avant": starts[-1].isoformat()}
            continue
        item["jour"] = row["jour"].isoformat()
        item["debut"] = row["debut"].isoformat()
        item["lignes"] = item["declarees"] + item["a_declarer"]
        item["montant"] = round(float(item["montant_declare"]) + float(item["montant_a_declarer"]), 3)
        item["validation"] = validations.get(item["jour"])
        item["quinzaine"] = row["debut"] < row["jour"]
        items.append(item)
    return {"items": items, "anterieur": older}


@router.get("/feuille/periodes")
def cash_sheet_periods(
    compagnie: int = Query(...),
    date_feuille: date = Query(..., alias="date", description="The most recent feuille listed is the one of this date"),
    nombre: int = Query(default=12, ge=1, le=48),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """"Lister" of the feuille de caisse: one line per feuille of the company, the half months from the one of the date
    back and the other days lines were declared on, each with the encaissements and the dépenses of its two journals
    and whether it is validated."""
    _ensure_journal_validated(db)
    _ensure_validated(db)
    days = _journal_days(date_feuille, nombre)
    starts = [_period_start(day) for day in days]
    params = {"starts": starts, "ends": days, "first": starts[-1], "last": days[0], "compagnie": compagnie, "excluded": EXCLUDED_COMPANIES}
    try:
        db.execute(text("SET LOCAL enable_nestloop = off"))
        receipts = db.execute(text(RECEIPT_PERIODS_SQL), params).mappings().all()
        expenses = db.execute(text(EXPENSE_PERIODS_SQL), {**params, "nature": None}).mappings().all()
        found = sorted({row["jour"] for row in [*receipts, *expenses] if row["jour"]})
        validated = db.execute(text(
            'SELECT jour, utilisateur, date_saisie FROM dbo."TFeuilleCaisseValide" WHERE code_compagnie = :c AND jour = ANY(CAST(:days AS date[]))'
        ), {"c": compagnie, "days": found}).mappings().all()
    except SQLAlchemyError as exc:
        raise _fail(exc) from exc
    finally:
        db.rollback()
    validations = {row["jour"]: {"utilisateur": row["utilisateur"], "date_saisie": row["date_saisie"].isoformat(timespec="minutes") if row["date_saisie"] else None}
                   for row in validated}
    sheets: dict[date, dict[str, Any]] = {}
    for rows, count, amount in ((receipts, "encaissements", "montant_encaissements"), (expenses, "depenses", "montant_depenses")):
        for row in rows:
            if row["jour"] is None:
                continue
            sheet = sheets.setdefault(row["jour"], {
                "jour": row["jour"].isoformat(), "debut": row["debut"].isoformat(), "quinzaine": row["debut"] < row["jour"],
                "encaissements": 0, "montant_encaissements": 0.0, "depenses": 0, "montant_depenses": 0.0,
                "validation": validations.get(row["jour"]),
            })
            sheet[count] = int(row["declarees"] or 0) + int(row["a_declarer"] or 0)
            sheet[amount] = round(float(row["montant_declare"] or 0) + float(row["montant_a_declarer"] or 0), 3)
    return {"items": [sheets[day] for day in sorted(sheets, reverse=True)]}


class ValiderJournal(BaseModel):
    type: str = Field(pattern="^(encaissement|depense)$")
    jour: date
    compagnie: int | None = None
    nature: str = Field(default="", pattern="^[SR]?$")


def _declared_on(db: Session, kind: str, day: date) -> bool:
    """Lines declared on that day: a journal the legacy software dated another day than the 15th / end of month."""
    table, extra = ('"RDetRegCli"', "") if kind == "encaissement" else ('"TDepense"', """ AND TRIM("Typ_dep") = 'T'""")
    return bool(db.execute(text(
        f"""SELECT 1 FROM dbo.{table} WHERE "Comptabiliser" = 'O' AND "Date_Comptabiliser" >= :d AND "Date_Comptabiliser" < :n{extra} LIMIT 1"""
    ), {"d": day, "n": day + timedelta(days=1)}).first())


def _journal_totals(db: Session, kind: str, jour: date, compagnie: int | None, nature: str | None) -> tuple[int, float]:
    """The journal of `jour` as its line of "Lister" counts it (declared on it and still to declare)."""
    params = {"starts": [_period_start(jour)], "ends": [jour], "first": _period_start(jour), "last": jour, "compagnie": compagnie,
              "excluded": EXCLUDED_COMPANIES}
    db.execute(text("SET LOCAL enable_nestloop = off"))
    sql = RECEIPT_PERIODS_SQL if kind == "E" else EXPENSE_PERIODS_SQL
    if kind == "D":
        params["nature"] = nature or None
    for row in db.execute(text(sql), params).mappings().all():
        if row["jour"] == jour:
            return (int(row["declarees"] or 0) + int(row["a_declarer"] or 0),
                    round(float(row["montant_declare"] or 0) + float(row["montant_a_declarer"] or 0), 3))
    return 0, 0.0


@router.post("/valider-journal")
def validate_journal(payload: ValiderJournal, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Validates the journal of `jour` (the 15th or the end of the month) as the legacy JEQ: everything paid by then and
    still to declare is declared on `jour` (encaissements; the dépenses of its half month still to comptabiliser), so the
    journal, its feuille de caisse and the legacy software give the same total. The returned figures are the whole
    journal: everything declared on `jour` once validated."""
    jour, compagnie = payload.jour, payload.compagnie
    _ensure_journal_validated(db)
    if not _is_period_end(jour) and not _declared_on(db, payload.type, jour):
        raise HTTPException(status_code=422, detail="Un journal est daté du 15, du 30 ou du dernier jour du mois.")
    name = str(user.get("sub", ""))[:50]
    kind = "E" if payload.type == "encaissement" else "D"
    withdrawn: list[str] = []
    try:
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('journal:' || :t || ':' || :j))"), {"t": kind, "j": jour.isoformat()})
        if kind == "E":
            lines = [line for line in _receipts(db, compagnie, jour, True, regles=True, pending_from=_receipt_pending_start(jour))]
            # declared on the 15th / end of month only (a journal the legacy software dated another day is only confirmed)
            to_declare = [line for line in lines if not line["comptabilise"] and not line["hors_journal"]] if _is_period_end(jour) else []
            for line in to_declare:
                _declare_receipt(db, line, jour, name)
        else:
            # the dépenses are comptabilisées by their tick (or when paid): one left unticked stays to comptabiliser, it is
            # not swept into the journal (and its feuille de caisse) by the validation
            ids: list[int] = []
            if ids:
                db.execute(text(
                    'UPDATE dbo."TDepense" SET "Comptabiliser" = \'O\', "Date_Comptabiliser" = :d '
                    'WHERE TRIM("Typ_dep") = \'T\' AND num_dep = ANY(CAST(:ids AS int[])) AND COALESCE("Comptabiliser", \'N\') <> \'O\''
                ), {"d": jour, "ids": ids})
                for num_dep in ids:
                    db.execute(text(
                        'INSERT INTO dbo."TDepenseValide" (num_dep, jour, utilisateur, date_saisie) '
                        "VALUES (:n, :j, :u, now() AT TIME ZONE 'Africa/Tunis') ON CONFLICT DO NOTHING"
                    ), {"n": num_dep, "j": jour, "u": name})
        count, amount = _journal_totals(db, kind, jour, compagnie, payload.nature)
        db.execute(text(
            'INSERT INTO dbo."TJournalValide" (type_journal, jour, code_compagnie, lignes, montant, retirees, utilisateur, date_saisie) '
            "VALUES (:t, :j, :c, :n, :m, :r, :u, now() AT TIME ZONE 'Africa/Tunis')"
        ), {"t": kind, "j": jour, "c": compagnie, "n": count, "m": amount, "r": len(withdrawn), "u": name})
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"jour": jour.isoformat(), "declarees": count, "montant": amount, "retirees": len(withdrawn)}
