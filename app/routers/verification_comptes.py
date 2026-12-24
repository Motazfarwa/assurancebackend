"""Module « Vérification des comptes compagnies » (module 599, for the users given it in Access users): is there a trou in the caisse of a company?

For each technique bank account of a company (TBanque, Type_Dep 'T'), on the date of the verification:

- primes encaissées non remises: the client settlement lines (RDetRegCli) of the payments deposited on the account
  (TRegCli.code_banque) since the start date, that are not on a feuille de caisse remise à la compagnie: not declared
  yet (not comptabilisées), or declared on a feuille not paid yet (the feuille of the current quinzaine);
- sinistres / ristournes non passés sur FC: the claim and rebate payments made from the account (TDepense 'T') since the
  start date that are not on a feuille remise;
- solde attendu = primes non remises − sinistres non passés; it is compared with the balance of the bank statement
  typed by the user (the écart: relevé − attendu; negative: money missing).

A feuille de caisse (company, day) is « remise » when its payment is recorded, as the agency does: a sortie diverse
« FC <COMPAGNIE> DU dd/mm/yyyy » (Typ_dep 'S') on an account of that company, dated by the verification date. Its
commission leaves the account by « COM FC … » at the same time, so a feuille remise leaves nothing on the account.

The balance the app computes from its own movements (as « Etat détaillé des comptes ») is given for information.
The balances typed are kept per verification date in dbo."TVerificationComptes" (app table, untouched by the .BAK syncs).
"""
import json
import re
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.routers.access import require_module
from app.database import get_db
from app.routers.journaux import EXCLUDED_COMPANIES

router = APIRouter(prefix="/api/verification-comptes", tags=["Vérification des comptes compagnies"])

TABLE_DDL = """
CREATE TABLE IF NOT EXISTS dbo."TVerificationComptes" (
    date_fin date PRIMARY KEY,
    date_debut date NOT NULL,
    releves jsonb NOT NULL,
    update_user varchar(50), update_date timestamp NOT NULL DEFAULT now()
)
"""
# « FC GAT DU 15/11/2026 », « FC MAGHREBIA 30/04/2026 », « FC CARTE VIE DU 01/12/2026 » (not « COM FC », « RS COM FC »)
FC_REMISE = re.compile(r"^\s*FC\s.*?(\d{1,2})[/-](\d{1,2})[/-](\d{4})")

ACCOUNTS_SQL = """
SELECT TRIM(b.code_banque) AS code_banque, TRIM(b.nom_banque) AS nom_banque, b."Code_Compagnie" AS code_compagnie,
       TRIM(c.nom_compagnie) AS nom_compagnie, COALESCE(b."Archive", FALSE) AS archive, b.date_ini::date AS date_ini,
       COALESCE(b.credit_ini, 0) - COALESCE(b.debit_ini, 0) AS solde_initial
FROM dbo."TBanque" b JOIN dbo."TCompagnie" c ON c.code_compagnie = b."Code_Compagnie"
WHERE TRIM(COALESCE(b."Type_Dep", '')) = 'T' AND UPPER(TRIM(c.nom_compagnie)) <> ALL(:excluded)
"""
# the sorties diverses « FC … » of the companies' accounts paid by the verification date
REMISES_SQL = """
SELECT TRIM(d.code_banque) AS code_banque, d.date_dep::date AS jour, d.mont_dep AS montant, TRIM(d.objet_dep) AS objet
FROM dbo."TDepense" d
WHERE TRIM(d."Typ_dep") = 'S' AND TRIM(d.code_banque) = ANY(:banques) AND d.date_dep < :apres AND UPPER(TRIM(d.objet_dep)) LIKE 'FC %'
"""
# the client settlement lines of the payments deposited on the accounts between the dates, with the company of their quittance
LINES_SQL = """
WITH l AS MATERIALIZED (
    SELECT TRIM(r.code_banque) AS code_banque, r.num_reg_cli, r.date_reg_cli::date AS date_reg, TRIM(r.code_client) AS code_client,
           TRIM(d."Num_quitance") AS num_quittance, COALESCE(d."Montant", 0) AS montant,
           CASE WHEN d."Comptabiliser" = 'O' AND d."Date_Comptabiliser" < :apres THEN d."Date_Comptabiliser"::date END AS jour_fc
    FROM dbo."RDetRegCli" d JOIN dbo."TRegCli" r ON r.num_reg_cli = d."Num_reg_cli"
    WHERE TRIM(r.code_banque) = ANY(:banques) AND r.date_reg_cli >= :debut AND r.date_reg_cli < :apres
      AND COALESCE(TRIM(r."Fectif"), 'N') <> 'O' AND COALESCE(TRIM(r.type_reg_cli), '') <> 'R'
),
q AS (
    SELECT DISTINCT ON (TRIM(num_quittance)) TRIM(num_quittance) AS num_quittance, TRIM(num_int) AS num_int
    FROM dbo."TQuittance" WHERE TRIM(num_quittance) IN (SELECT num_quittance FROM l) ORDER BY TRIM(num_quittance)
),
p AS (
    SELECT DISTINCT ON (TRIM(num_int)) TRIM(num_int) AS num_int, code_compagnie
    FROM dbo."TPolice" WHERE TRIM(num_int) IN (SELECT num_int FROM q) ORDER BY TRIM(num_int), effet DESC NULLS LAST
)
SELECT l.*, p.code_compagnie, TRIM(c.nom_client) AS nom_client
FROM l LEFT JOIN q ON q.num_quittance = l.num_quittance LEFT JOIN p ON p.num_int = q.num_int
LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = l.code_client
"""
# the claim and rebate payments made from the accounts between the dates, with the company of their police
CLAIMS_SQL = """
WITH d AS MATERIALIZED (
    SELECT TRIM(d.code_banque) AS code_banque, d.num_dep, d.date_dep::date AS date_dep, COALESCE(d.mont_dep, 0) AS montant,
           TRIM(d.num_police) AS num_police, TRIM(d.code_client) AS code_client, TRIM(d.code_type) AS code_type,
           COALESCE(NULLIF(TRIM(d.sinistre), ''), TRIM(d.num_quittance)) AS numero,
           CASE WHEN d."Comptabiliser" = 'O' AND d."Date_Comptabiliser" < :apres THEN d."Date_Comptabiliser"::date END AS jour_fc
    FROM dbo."TDepense" d
    WHERE TRIM(d."Typ_dep") = 'T' AND TRIM(d.code_banque) = ANY(:banques) AND d.date_dep >= :debut AND d.date_dep < :apres
),
p AS (
    SELECT DISTINCT ON (TRIM(num_police)) TRIM(num_police) AS num_police, code_compagnie
    FROM dbo."TPolice" WHERE TRIM(num_police) IN (SELECT num_police FROM d) ORDER BY TRIM(num_police), effet DESC NULLS LAST
)
SELECT d.*, p.code_compagnie, TRIM(c.nom_client) AS nom_client, TRIM(t.libelle) AS libelle
FROM d LEFT JOIN p ON p.num_police = d.num_police LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = d.code_client
LEFT JOIN dbo.ttype_dep t ON TRIM(t.code_type) = d.code_type
"""
# the account's balance as the app computes it (Etat détaillé des comptes): opening balance + movements up to the date
APP_BALANCE_SQL = """
SELECT b, SUM(m) AS mouvements FROM (
    SELECT TRIM(r.code_banque) AS b, r.mont_reg_cli AS m FROM dbo."TRegCli" r JOIN dbo."TBanque" k ON TRIM(k.code_banque) = TRIM(r.code_banque)
    WHERE TRIM(r.code_banque) = ANY(:banques) AND r.date_reg_cli >= COALESCE(k.date_ini, '1900-01-01') AND r.date_reg_cli < :apres
      AND COALESCE(TRIM(r.type_reg_cli), '') <> 'R' AND COALESCE(TRIM(r."Fectif"), 'N') <> 'O'
    UNION ALL
    SELECT TRIM(d.code_banque), CASE WHEN TRIM(d."Typ_dep") = 'E' THEN d.mont_dep ELSE -d.mont_dep END
    FROM dbo."TDepense" d JOIN dbo."TBanque" k ON TRIM(k.code_banque) = TRIM(d.code_banque)
    WHERE TRIM(d.code_banque) = ANY(:banques) AND d.date_dep >= COALESCE(k.date_ini, '1900-01-01') AND d.date_dep < :apres
) m GROUP BY b
"""


def _fail(exc: SQLAlchemyError) -> HTTPException:
    return HTTPException(status_code=503, detail=f"Base de données indisponible : {exc.__class__.__name__}.")


def remise_day(objet: str) -> date | None:
    """The day of the feuille a sortie « FC … dd/mm/yyyy » pays (None: not the payment of a feuille)."""
    found = FC_REMISE.match((objet or "").upper())
    if not found:
        return None
    try:
        return date(int(found.group(3)), int(found.group(2)), int(found.group(1)))
    except ValueError:
        return None


def _r(value: float) -> float:
    return round(value + 0.0, 3)


def verify(db: Session, debut: date, fin: date, releves: dict[str, float]) -> dict[str, Any]:
    apres = fin + timedelta(days=1)
    accounts = [dict(row) for row in db.execute(text(ACCOUNTS_SQL), {"excluded": EXCLUDED_COMPANIES}).mappings().all()]
    codes = [account["code_banque"] for account in accounts]
    owner = {account["code_banque"]: account["code_compagnie"] for account in accounts}
    params = {"banques": codes, "debut": debut, "apres": apres}
    db.execute(text("SET LOCAL enable_nestloop = off"))  # as the feuille de caisse (planner issue on the legacy tables)
    remises: dict[int, dict[date, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for row in db.execute(text(REMISES_SQL), params).mappings().all():
        day = remise_day(row["objet"])
        if day:
            remises[owner[row["code_banque"]]][day].append({"date": row["jour"].isoformat(), "montant": _r(float(row["montant"] or 0)), "objet": row["objet"]})
    lines = db.execute(text(LINES_SQL), params).mappings().all()
    claims = db.execute(text(CLAIMS_SQL), params).mappings().all()
    app_balance = {row["b"]: float(row["mouvements"] or 0) for row in db.execute(text(APP_BALANCE_SQL), params).mappings().all()}

    def state(company: int | None, jour_fc: date | None) -> str | None:
        """None: on a feuille remise; else why the amount is still on the account."""
        if jour_fc is None:
            return "non_comptabilise"
        if company is not None and jour_fc in remises.get(company, {}):
            return None
        return "fc_non_remise"

    per_account: dict[str, dict[str, Any]] = {code: {"primes": [], "sinistres": []} for code in codes}
    for row in lines:
        why = state(row["code_compagnie"], row["jour_fc"])
        if why:
            per_account[row["code_banque"]]["primes"].append({
                "date": row["date_reg"].isoformat(), "num_reg_cli": row["num_reg_cli"], "code_client": row["code_client"],
                "nom_client": row["nom_client"] or "", "num_quittance": row["num_quittance"], "montant": _r(float(row["montant"])),
                "etat": why, "jour_fc": row["jour_fc"].isoformat() if row["jour_fc"] else None,
                "autre_compagnie": row["code_compagnie"] is not None and row["code_compagnie"] != owner[row["code_banque"]],
                "sans_compagnie": row["code_compagnie"] is None,
            })
    for row in claims:
        why = state(row["code_compagnie"], row["jour_fc"])
        if why:
            per_account[row["code_banque"]]["sinistres"].append({
                "date": row["date_dep"].isoformat(), "num_dep": row["num_dep"], "code_client": row["code_client"], "nom_client": row["nom_client"] or "",
                "numero": row["numero"] or "", "libelle": row["libelle"] or row["code_type"] or "", "montant": _r(float(row["montant"])),
                "etat": why, "jour_fc": row["jour_fc"].isoformat() if row["jour_fc"] else None,
            })

    companies: dict[int, dict[str, Any]] = {}
    for account in sorted(accounts, key=lambda item: (item["nom_compagnie"], item["archive"], item["code_banque"])):
        code = account["code_banque"]
        detail = per_account[code]
        primes = _r(sum(item["montant"] for item in detail["primes"]))
        sinistres = _r(sum(item["montant"] for item in detail["sinistres"]))
        typed = releves.get(code)
        # an archived account with nothing to verify and no balance typed is not listed
        if account["archive"] and not detail["primes"] and not detail["sinistres"] and typed is None:
            continue
        attendu = _r(primes - sinistres)
        entry = {
            "code_banque": code, "nom_banque": account["nom_banque"], "archive": account["archive"],
            "primes_non_remises": primes,
            "primes_non_comptabilisees": _r(sum(item["montant"] for item in detail["primes"] if item["etat"] == "non_comptabilise")),
            "primes_fc_non_remise": _r(sum(item["montant"] for item in detail["primes"] if item["etat"] == "fc_non_remise")),
            "primes_autres_compagnies": _r(sum(item["montant"] for item in detail["primes"] if item["autre_compagnie"])),
            "sinistres_non_passes": sinistres, "solde_attendu": attendu,
            "solde_releve": typed, "ecart": None if typed is None else _r(typed - attendu),
            "solde_app": _r(float(account["solde_initial"] or 0) + app_balance.get(code, 0.0)),
            "primes": sorted(detail["primes"], key=lambda item: (item["date"], item["num_quittance"])),
            "sinistres": sorted(detail["sinistres"], key=lambda item: (item["date"], item["num_dep"])),
        }
        company = companies.setdefault(account["code_compagnie"], {
            "code_compagnie": account["code_compagnie"], "nom_compagnie": account["nom_compagnie"], "comptes": [],
            "dernieres_remises": [],
        })
        company["comptes"].append(entry)
    for code, company in companies.items():
        days = sorted(remises.get(code, {}), reverse=True)[:3]
        company["dernieres_remises"] = [{"jour": day.isoformat(), "sorties": remises[code][day]} for day in days]
        for key in ("primes_non_remises", "sinistres_non_passes", "solde_attendu"):
            company[key] = _r(sum(account[key] for account in company["comptes"]))
        typed = [account["solde_releve"] for account in company["comptes"]]
        company["solde_releve"] = None if any(value is None for value in typed) else _r(sum(typed))
        company["ecart"] = None if company["solde_releve"] is None else _r(company["solde_releve"] - company["solde_attendu"])
    result = sorted(companies.values(), key=lambda item: item["nom_compagnie"])
    totals = {key: _r(sum(company[key] for company in result)) for key in ("primes_non_remises", "sinistres_non_passes", "solde_attendu")}
    complete = all(company["solde_releve"] is not None for company in result)
    totals["solde_releve"] = _r(sum(company["solde_releve"] for company in result)) if complete and result else None
    totals["ecart"] = None if totals["solde_releve"] is None else _r(totals["solde_releve"] - totals["solde_attendu"])
    return {"date_debut": debut.isoformat(), "date_fin": fin.isoformat(), "compagnies": result, "total": totals}


def default_start(fin: date) -> date:
    """The 16th of the month before the verification date (24/12/2026 → 16/11/2026; 10/01/2027 → 16/12/2026)."""
    return date(fin.year - 1, 12, 16) if fin.month == 1 else date(fin.year, fin.month - 1, 16)


def _saved(db: Session, fin: date) -> dict[str, Any] | None:
    row = db.execute(text('SELECT date_debut, releves, update_user, update_date FROM dbo."TVerificationComptes" WHERE date_fin = :f'), {"f": fin}).mappings().first()
    if not row:
        return None
    return {"date_debut": row["date_debut"].isoformat(), "releves": row["releves"], "update_user": (row["update_user"] or "").strip(),
            "update_date": row["update_date"].isoformat(timespec="minutes") if row["update_date"] else None}


@router.get("")
def get_verification(
    date_fin: date = Query(...),
    date_debut: date | None = Query(default=None, description="Empty: the start saved for date_fin, else the 16th of the month before"),
    _: dict[str, Any] = Depends(require_module("599")),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """The verification on date_fin: for each company and account, the primes not remises, the claims not on a feuille,
    the solde attendu and, with the balances typed (saved for that date), the écart."""
    try:
        db.execute(text(TABLE_DDL))
        db.commit()
        saved = _saved(db, date_fin)
        # the start: as saved with this verification, else the 16th of the month before (the feuille de caisse of the
        # 2nd quinzaine of that month is remise in the month of the verification)
        debut = date_debut or (date.fromisoformat(saved["date_debut"]) if saved else default_start(date_fin))
        if debut > date_fin:
            raise HTTPException(status_code=422, detail="La date de départ est après la date de vérification.")
        releves = {key: float(value) for key, value in (saved or {}).get("releves", {}).items() if value is not None}
        result = verify(db, debut, date_fin, releves)
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    finally:
        db.rollback()
    return {**result, "enregistrement": saved}


class VerificationIn(BaseModel):
    date_debut: date
    date_fin: date
    releves: dict[str, float | None] = Field(default_factory=dict, max_length=200)  # code_banque -> balance of the statement


@router.put("")
def save_verification(payload: VerificationIn, user: dict[str, Any] = Depends(require_module("599")), db: Session = Depends(get_db)) -> dict[str, Any]:
    if payload.date_debut > payload.date_fin:
        raise HTTPException(status_code=422, detail="La date de départ est après la date de vérification.")
    releves = {key.strip()[:15]: round(value, 3) for key, value in payload.releves.items() if value is not None and key.strip()}
    try:
        db.execute(text(TABLE_DDL))
        db.execute(text(
            'INSERT INTO dbo."TVerificationComptes" (date_fin, date_debut, releves, update_user, update_date) '
            "VALUES (:f, :d, CAST(:r AS jsonb), :u, now() AT TIME ZONE 'Africa/Tunis') "
            "ON CONFLICT (date_fin) DO UPDATE SET date_debut = EXCLUDED.date_debut, releves = EXCLUDED.releves, "
            "update_user = EXCLUDED.update_user, update_date = EXCLUDED.update_date"),
            {"f": payload.date_fin, "d": payload.date_debut, "r": json.dumps(releves), "u": str(user.get("sub", ""))[:50]})
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise _fail(exc) from exc
    return {"date_fin": payload.date_fin.isoformat(), "enregistre": True}
