"""« Importer un fichier » of the états financiers des opérations journalières: the lines of the old software's état
(read from its PDF / Excel in the browser) saved in the database, so the état shows them when it is opened again.

- Technique, Opé R (client payments): one règlement per pièce (TRegCli, with its TPiece for the date of the chèque), one
  RDetRegCli line per quittance paid, whose solde goes down (as « Gestion des chèques » does). The file has no quittance
  number: the quittance is found by its police + échéance (+ prime when several); a line whose quittance is not found
  for sure is not saved. What the pièce pays over its quittances is the trop perçu line, as the app writes it.
- Technique, Opé D, and Divers: TDepense. The file does not say their nature and type: unless given, they are taken from
  the database (_auto_kind): a claim's branch (as the app's claim payments), else the type of the earlier dépenses of the
  same bénéficiaire or claim / ristourne number, else the type most used for the nature. The entrées (Opé R) of Divers
  are Entrées diverses ('E').

Two steps: `apply` false only says what would be saved (nothing written), true saves it all in one transaction. A line
already in the database (same client, pièce, date and amount) is never saved twice. The next .BAK sync replaces these
tables with the old software's rows, which hold the same operations.
"""
import re
from collections import OrderedDict
from datetime import date
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import require_current_user
from app.database import get_db
from app.routers.journaux import OVERPAID_RECEIPT

router = APIRouter(prefix="/api/journaux/financier/import", tags=["Journaux techniques"], dependencies=[Depends(require_current_user)])

TOLERANCE = 0.001


class Line(BaseModel):
    ope: str = Field(max_length=2)
    date_op: date | None = None
    code_client: str = Field(default="", max_length=200)
    nom_client: str = Field(default="", max_length=200)
    num_police: str = Field(default="", max_length=200)
    echeance: date | None = None
    prime: float | None = None
    reglement: float | None = None
    total: float | None = None
    num_cheq: str = Field(default="", max_length=200)
    date_cheq: date | None = None
    compte: str = Field(default="", max_length=200)
    sin_rist: str = Field(default="", max_length=200)
    beneficiaire: str = Field(default="", max_length=200)

    @model_validator(mode="before")
    @classmethod
    def from_file(cls, values: Any) -> Any:
        """A line as the file gives it: an empty cell ('' / null) is no value, a number read in a text column (a client
        code from Excel) is its text, an amount written « 1 049,840 » its number."""
        if not isinstance(values, dict):
            return values
        out = dict(values)
        for name, field in cls.model_fields.items():
            value = out.get(name)
            if field.annotation is str:
                out[name] = "" if value is None else (str(int(value)) if isinstance(value, float) and value.is_integer() else str(value))
            elif value is None or (isinstance(value, str) and not value.strip()):
                out[name] = None
            elif name in ("prime", "reglement", "total") and isinstance(value, str):
                try:
                    out[name] = float(value.replace(" ", "").replace(" ", "").replace(",", "."))
                except ValueError:
                    out[name] = None
        return out


class ExpenseKind(BaseModel):
    typ_dep: str = Field(pattern="^[TSDFE]$")
    code_type: str = Field(min_length=1, max_length=10)
    mod_dep: str = Field(default="C", pattern="^[CVETB]$")


class ImportIn(BaseModel):
    type: Literal["technique", "divers"]
    items: list[Line] = Field(max_length=2000)
    # the nature and type of the dépenses (Opé D) and, for Divers, of the entrées (Opé R)
    depense: ExpenseKind | None = None
    entree: ExpenseKind | None = None
    apply: bool = False


def _text(value: str | None) -> str:
    return (value or "").strip()


def _money(value: float | None) -> float:
    return round(float(value or 0), 3)


def _result(line: Line, index: int, status: str, detail: str = "") -> dict[str, Any]:
    # status: nouveau (saved / to save), existe (already in the database), ignore (not saved, detail says why),
    # corrige (already saved as a trop perçu, now put on its quittance)
    return {"index": index, "ope": line.ope, "code_client": line.code_client, "nom_client": line.nom_client,
            "num_cheq": line.num_cheq, "montant": _money(line.reglement), "statut": status, "detail": detail}


# ---- Technique, Opé R: client payments --------------------------------------------------------------------------------

def _payments(items: list[tuple[int, Line]]) -> list[dict[str, Any]]:
    """The règlements of the file: the lines of one pièce (date, client, N° chèque) together, its amount the Total of the
    file (else the sum of its lines). Lines with neither police nor pièce are left apart (trop perçu or unknown)."""
    groups: "OrderedDict[tuple, dict[str, Any]]" = OrderedDict()
    loose: list[tuple[int, Line]] = []
    for index, line in items:
        piece, police = _text(line.num_cheq)[:20], _text(line.num_police)
        if not piece and not police:
            loose.append((index, line))
            continue
        key = (line.date_op, _text(line.code_client)[:8], piece or f"#{index}")
        group = groups.setdefault(key, {"date": line.date_op, "client": _text(line.code_client)[:8], "piece": piece, "lines": [],
                                        "total": None, "date_cheq": None, "compte": "", "extra": []})
        group["lines"].append((index, line))
        if line.total is not None and line.total > 0:
            group["total"] = max(group["total"] or 0, _money(line.total))
        group["date_cheq"] = group["date_cheq"] or line.date_cheq
        group["compte"] = group["compte"] or _text(line.compte)[:15]
    for group in groups.values():
        paid = round(sum(_money(line.reglement) for _, line in group["lines"]), 3)
        group["montant"] = group["total"] if group["total"] is not None else paid
    # a line without police nor pièce is the trop perçu of a pièce of the same client and day: its total minus its lines
    unmatched = []
    for index, line in loose:
        for group in groups.values():
            paid = round(sum(_money(item.reglement) for _, item in group["lines"] + group["extra"]), 3)
            if group["date"] == line.date_op and group["client"] == _text(line.code_client) and abs(group["montant"] - paid - _money(line.reglement)) < TOLERANCE:
                group["extra"].append((index, line))
                break
        else:
            unmatched.append({"loose": (index, line)})
    return list(groups.values()) + unmatched


POLICE_KEY_SQL = "LTRIM(UPPER(regexp_replace(num_int, '[^0-9A-Za-z]', '', 'g')), '0')"


def _police_key(police: str) -> str:
    """A N° police without separators nor leading zeros, to compare the file's number with the base's."""
    return re.sub(r"[^0-9A-Za-z]", "", police).upper().lstrip("0")


def _quittance(db: Session, line: Line) -> tuple[dict[str, Any] | None, str]:
    """The quittance a line pays: its police and échéance (and its prime if several match)."""
    police = _text(line.num_police)
    if not police or line.echeance is None:
        return None, "N° police ou échéance manquant : quittance introuvable."
    select = 'SELECT TRIM(num_quittance) AS num_quittance, montant_quittance, COALESCE(solde_quittance, 0) AS solde FROM dbo."TQuittance" '
    rows = db.execute(text(select + "WHERE TRIM(num_int) = :police AND echeance::date = :echeance"),
                      {"police": police, "echeance": line.echeance}).mappings().all()
    key = _police_key(police)
    if not rows and key and _text(line.code_client):
        # the number as the file writes it: without the zero its branch code starts with (GAT 011201926720 read as a
        # number: 11201926720), with separators (011/201926720) or without the branch code (201926720); looked for among
        # the client's quittances only
        rows = db.execute(text(
            select + "WHERE TRIM(code_client) = :client AND echeance::date = :echeance AND ("
            f"{POLICE_KEY_SQL} = :key OR (length(:key) >= 6 AND {POLICE_KEY_SQL} LIKE '%' || :key))"
        ), {"client": _text(line.code_client)[:8], "echeance": line.echeance, "key": key}).mappings().all()
    if len(rows) > 1 and line.prime is not None:
        rows = [row for row in rows if abs(float(row["montant_quittance"] or 0) - _money(line.prime)) < TOLERANCE] or rows
    if not rows:
        return None, f"Aucune quittance de la police {police} à l’échéance {line.echeance:%d/%m/%Y}."
    if len(rows) > 1:
        return None, f"Plusieurs quittances de la police {police} à l’échéance {line.echeance:%d/%m/%Y} : à saisir à la main."
    return dict(rows[0]), ""


def _plan_payment(db: Session, group: dict[str, Any], used: dict[str, float]) -> dict[str, Any]:
    """What to save for a règlement of the file: every line is saved (only a line without date, client or amount is not).
    A line is put on its quittance (found by police + échéance), even when it pays more than the quittance still owes
    (the file is the old software's: the quittance is then settled); a line whose quittance is not found is kept as the
    client's trop perçu (the placeholder quittance, as the app writes what a pièce pays over its quittances).
    used: what the règlements planned before in the file already pay on each quittance."""
    if "loose" in group:  # neither police nor pièce, and not the trop perçu of a pièce: its own règlement, a trop perçu
        index, line = group["loose"]
        group = {"date": line.date_op, "client": _text(line.code_client)[:8], "piece": "", "lines": [(index, line)], "extra": [],
                 "total": None, "date_cheq": line.date_cheq, "compte": _text(line.compte)[:15], "montant": _money(line.reglement)}
    lines, extra = group["lines"], group["extra"]
    every = lines + extra
    if not group["client"] or group["date"] is None:
        return {"ok": False, "results": [_result(line, index, "ignore", "Date ou code client manquant.") for index, line in every]}
    known = db.execute(text(
        'SELECT num_reg_cli FROM dbo."TRegCli" WHERE TRIM(code_client) = :client AND date_reg_cli::date = :date '
        "AND TRIM(COALESCE(num_piece, '')) = :piece AND ABS(mont_reg_cli - :montant) < 0.001 LIMIT 1"
    ), {"client": group["client"], "date": group["date"], "piece": group["piece"], "montant": group["montant"]}).scalar()
    already = {"ok": False, "results": [_result(line, index, "existe", f"Déjà enregistré (règlement n° {known}).") for index, line in every]}
    # already saved, wholly as a trop perçu (its quittance was not found then, e.g. a N° police written without its
    # branch code) and not comptabilisé: importing the file again puts it on its quittance, when it is found now
    repair = known is not None and _only_overpaid(db, known)
    if known is not None and not repair:
        return already
    allocations, results = [], []
    mine: dict[str, float] = {}
    for index, line in lines:
        montant = _money(line.reglement)
        if montant <= 0:
            results.append(_result(line, index, "ignore", "Montant du règlement manquant."))
            continue
        quittance, why = _quittance(db, line) if _text(line.num_police) else (None, "")
        if quittance is None:
            results.append(_result(line, index, "nouveau", f"Trop perçu du client (sans quittance{' : ' + why if why else ''})"))
            continue
        number = quittance["num_quittance"]
        left = float(quittance["solde"]) - used.get(number, 0) - mine.get(number, 0)
        mine[number] = mine.get(number, 0) + montant
        allocations.append((index, line, number, montant))
        results.append(_result(line, index, "corrige" if repair else "nouveau", f"Quittance {number}" + (f" (reste à payer {max(left, 0):.3f} dépassé)" if montant > left + TOLERANCE else "")
                               + (f" : règlement n° {known} corrigé (N° police retrouvé)" if repair else "")))
    results += [_result(line, index, "nouveau", "Trop perçu de la pièce") for index, line in extra]
    if repair and not allocations:
        return already
    lines_total = round(sum(_money(line.reglement) for _, line in every if _money(line.reglement) > 0), 3)
    if lines_total <= 0:
        return {"ok": False, "results": results}
    # the amount of the pièce: its Total in the file, never less than what its lines pay
    group["montant"] = max(group["montant"] or 0, lines_total)
    for number, montant in mine.items():
        used[number] = used.get(number, 0) + montant
    if repair:
        # the lines still without quittance stay as they were (already saved)
        results = [result if result["statut"] == "corrige" else {**result, "statut": "existe", "detail": f"Déjà enregistré (règlement n° {known})."} for result in results]
        group["montant"] = float(db.execute(text('SELECT mont_reg_cli FROM dbo."TRegCli" WHERE num_reg_cli = :n'), {"n": known}).scalar() or 0)
    return {"ok": True, "group": group, "allocations": allocations, "repair": known if repair else None,
            "results": sorted(results, key=lambda result: result["index"])}


def _only_overpaid(db: Session, numero: int) -> bool:
    """A règlement whose lines are all the trop perçu placeholder, none comptabilisée nor validée."""
    rows = db.execute(text(
        'SELECT TRIM("Num_quitance") AS quittance, COALESCE(TRIM("Comptabiliser"), \'N\') AS compta, COALESCE(TRIM("Validation"), \'N\') AS valide '
        'FROM dbo."RDetRegCli" WHERE "Num_reg_cli" = :n'), {"n": numero}).mappings().all()
    return bool(rows) and all(row["quittance"] == OVERPAID_RECEIPT and row["compta"] != "O" and row["valide"] != "O" for row in rows)


def _save_payment(db: Session, plan: dict[str, Any], user: str) -> None:
    group, allocations = plan["group"], plan["allocations"]
    repair = plan.get("repair")
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('dbo.TRegCli.num_reg_cli'))"))
    numero = repair if repair is not None else db.execute(text('SELECT COALESCE(MAX(num_reg_cli), 0) + 1 FROM dbo."TRegCli"')).scalar()
    values = {"numero": numero, "date": group["date"], "client": group["client"], "piece": group["piece"], "montant": group["montant"],
              "compte": group["compte"] or None, "user": user[:20], "typ": "C" if group["piece"] else "R",
              "date_cheq": group["date_cheq"] or group["date"]}
    if repair is not None:
        # the règlement stays; its trop perçu line is replaced by the lines of its quittances (and what is left over)
        db.execute(text('DELETE FROM dbo."RDetRegCli" WHERE "Num_reg_cli" = :numero AND TRIM("Num_quitance") = :overpaid'), {**values, "overpaid": OVERPAID_RECEIPT})
    else:
        db.execute(text(
            'INSERT INTO dbo."TRegCli" (num_reg_cli, date_reg_cli, code_client, type_reg_cli, num_piece, mont_reg_cli, code_banque, "Fectif", "Create_User", "Create_Date") '
            "VALUES (:numero, :date, :client, :typ, :piece, :montant, :compte, 'N', :user, now())"
        ), values)
    # the pièce, for the date of the chèque the état shows (TPiece.datep), unless it is already there
    if group["piece"] and db.execute(text('SELECT 1 FROM dbo."TPiece" WHERE TRIM(nump) = :piece AND TRIM(code_client) = :client LIMIT 1'), values).first() is None:
        db.execute(text(
            'INSERT INTO dbo."TPiece" (nump, datep, dates, montant, typep, verser, code_banque, code_client, dep_rec, regle, "Create_User", "Create_Date") '
            "VALUES (:piece, :date_cheq, now(), :montant, 'C', 'O', NULL, :client, 'R', 'O', :user, now())"
        ), values)
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('dbo.RDetRegCli.Num_Recu'))"))
    recu = db.execute(text('SELECT COALESCE(MAX("Num_Recu"), 0) FROM dbo."RDetRegCli"')).scalar()
    for _, _, quittance, montant in allocations:
        solde = db.execute(text('SELECT COALESCE(solde_quittance, 0) FROM dbo."TQuittance" WHERE TRIM(num_quittance) = :q FOR UPDATE'), {"q": quittance}).scalar() or 0
        left = max(round(float(solde) - montant, 3), 0.0)  # a quittance paid more than it owed is settled, not negative
        left = 0.0 if left < TOLERANCE else left
        recu += 1
        db.execute(text(
            'INSERT INTO dbo."RDetRegCli" ("Num_Recu", "Num_reg_cli", "Num_quitance", "Ncpt", "Montant", "Validation", "Comptabiliser", '
            '"Acompte_Solde", "Solde_Quittance", create_user, create_date) '
            "VALUES (:recu, :numero, :quittance, :client, :montant, 'N', 'N', :acompte, :left, :user, now())"
        ), {**values, "recu": recu, "quittance": quittance, "montant": montant, "acompte": "S" if left <= 0 else "A", "left": left})
        db.execute(text('UPDATE dbo."TQuittance" SET solde_quittance = :left, "Date_Reglement" = :date WHERE TRIM(num_quittance) = :quittance'),
                   {"left": left, "date": group["date"], "quittance": quittance})
    surplus = round(group["montant"] - sum(item[3] for item in allocations), 3)
    if surplus > TOLERANCE:
        db.execute(text(
            'INSERT INTO dbo."RDetRegCli" ("Num_Recu", "Num_reg_cli", "Num_quitance", "Ncpt", "Montant", create_user, create_date) '
            "VALUES (0, :numero, :overpaid, :client, :surplus, :user, now())"
        ), {**values, "overpaid": OVERPAID_RECEIPT, "surplus": surplus})


# ---- dépenses / entrées (TDepense) ------------------------------------------------------------------------------------

def _check_kind(db: Session, kind: ExpenseKind | None, what: str) -> ExpenseKind:
    if kind is None:
        raise HTTPException(status_code=422, detail=f"Choisissez la nature et le type des {what} du fichier.")
    if db.execute(text("SELECT 1 FROM dbo.ttype_dep WHERE TRIM(code_type) = :c AND TRIM(typ_dep) = :n"),
                  {"c": kind.code_type.strip(), "n": kind.typ_dep}).first() is None:
        raise HTTPException(status_code=422, detail=f"Le type {kind.code_type} n’appartient pas à la nature choisie pour les {what}.")
    return kind


# the type of a claim payment by the claim's branch, as « Règlement sinistre » writes it (sinistres.CLAIM_EXPENSE_TYPES)
CLAIM_TYPES = {1: "T04", 2: "T03", 12: "T06"}


def _auto_kind(db: Session, line: Line, natures: tuple[str, ...], cache: dict[str, Any]) -> ExpenseKind | None:
    """The nature and type of a dépense / entrée of the file, from the database (None: no type known for these natures)."""
    mode = "C" if _text(line.num_cheq) else "E"
    number = _text(line.sin_rist)
    if "T" in natures and number:
        branch = db.execute(text(
            'SELECT "Code_Type_Branche" FROM dbo."Sinistre" WHERE TRIM("Num_Sinistre_Compagnie_Assure") = :n OR TRIM("Num_Sinistre_Agence") = :n LIMIT 1'
        ), {"n": number}).scalar()
        if branch is not None:
            return ExpenseKind(typ_dep="T", code_type=CLAIM_TYPES.get(int(branch), "T05"), mod_dep=mode)
    keys = [("sinistre", number), ("objet_dep", _text(line.beneficiaire))]
    for column, value in keys:
        if not value:
            continue
        row = db.execute(text(
            f'SELECT TRIM("Typ_dep") AS typ, TRIM(code_type) AS code FROM dbo."TDepense" WHERE TRIM("Typ_dep") = ANY(:natures) '
            f"AND TRIM({column}) = :v AND TRIM(COALESCE(code_type, '')) <> '' ORDER BY date_dep DESC LIMIT 1"
        ), {"natures": list(natures), "v": value}).mappings().first()
        if row is not None:
            return ExpenseKind(typ_dep=row["typ"], code_type=row["code"], mod_dep=mode)
    key = ",".join(natures)
    if key not in cache:
        cache[key] = db.execute(text(
            'SELECT TRIM("Typ_dep") AS typ, TRIM(code_type) AS code FROM dbo."TDepense" WHERE TRIM("Typ_dep") = ANY(:natures) '
            "AND TRIM(COALESCE(code_type, '')) <> '' GROUP BY 1, 2 ORDER BY count(*) DESC LIMIT 1"
        ), {"natures": list(natures)}).mappings().first()
    row = cache[key]
    return ExpenseKind(typ_dep=row["typ"], code_type=row["code"], mod_dep=mode) if row is not None else None


def _plan_auto(db: Session, index: int, line: Line, natures: tuple[str, ...], cache: dict[str, Any]) -> dict[str, Any]:
    kind = _auto_kind(db, line, natures, cache)
    if kind is None:
        return {"ok": False, "results": [_result(line, index, "ignore", "Aucun type de dépense connu dans la base pour cette opération.")]}
    return _plan_expense(db, index, line, kind)


def _plan_expense(db: Session, index: int, line: Line, kind: ExpenseKind) -> dict[str, Any]:
    montant = _money(line.reglement)
    if line.date_op is None or montant <= 0:
        return {"ok": False, "results": [_result(line, index, "ignore", "Date ou montant manquant.")]}
    known = db.execute(text(
        'SELECT num_dep FROM dbo."TDepense" WHERE TRIM("Typ_dep") = :typ AND date_dep::date = :date AND ABS(mont_dep - :montant) < 0.001 '
        "AND TRIM(COALESCE(num_cheq, '')) = :piece LIMIT 1"
    ), {"typ": kind.typ_dep, "date": line.date_op, "montant": montant, "piece": _text(line.num_cheq)[:20]}).scalar()
    if known is not None:
        return {"ok": False, "results": [_result(line, index, "existe", f"Déjà enregistré (n° {known}).")]}
    return {"ok": True, "line": line, "kind": kind, "results": [_result(line, index, "nouveau", f"{kind.typ_dep} · type {kind.code_type}")]}


def _save_expense(db: Session, plan: dict[str, Any], user: str) -> None:
    line, kind = plan["line"], plan["kind"]
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('dbo.TDepense.num_dep'))"))
    number = db.execute(text('SELECT COALESCE(MAX(num_dep), 0) + 1 FROM dbo."TDepense" WHERE "Typ_dep" = :t'), {"t": kind.typ_dep}).scalar()
    db.execute(text(
        'INSERT INTO dbo."TDepense" (num_dep, "Typ_dep", date_dep, mont_dep, objet_dep, code_banque, num_cheq, date_cheq, code_client, '
        'num_police, sinistre, num_quittance, mod_dep, code_type, "Comptabiliser", "Validation", "Create_User", "Create_Date") '
        "VALUES (:num, :typ, :date, :montant, :objet, :compte, :piece, :date_cheq, :client, :police, :sinistre, '', :mode, :code_type, 'N', 'N', :user, now())"
    ), {
        "num": number, "typ": kind.typ_dep, "date": line.date_op, "montant": _money(line.reglement),
        "objet": _text(line.beneficiaire)[:50] or None, "compte": _text(line.compte)[:15] or None, "piece": _text(line.num_cheq)[:20] or None,
        "date_cheq": line.date_cheq or line.date_op, "client": _text(line.code_client)[:8], "police": _text(line.num_police)[:15] or None,
        "sinistre": _text(line.sin_rist)[:20], "mode": kind.mod_dep, "code_type": kind.code_type.strip(), "user": user[:20],
    })


@router.post("")
def import_operations(payload: ImportIn, user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    items = list(enumerate(payload.items))
    receipts = [(i, line) for i, line in items if line.ope.upper() == "R"]
    expenses = [(i, line) for i, line in items if line.ope.upper() == "D"]
    try:
        plans: list[dict[str, Any]] = []
        cache: dict[str, Any] = {}

        def expenses_of(lines: list[tuple[int, Line]], given: ExpenseKind | None, natures: tuple[str, ...], what: str) -> list[dict[str, Any]]:
            if not lines:
                return []
            if given is not None:  # a type given by the caller, the same for every line
                kind = _check_kind(db, given, what)
                return [_plan_expense(db, i, line, kind) for i, line in lines]
            return [_plan_auto(db, i, line, natures, cache) for i, line in lines]

        if payload.type == "technique":
            used: dict[str, float] = {}
            plans += [_plan_payment(db, group, used) for group in _payments(receipts)]
            plans += expenses_of(expenses, payload.depense, ("T",), "dépenses")
        else:
            plans += expenses_of(expenses, payload.depense, ("S", "D", "F"), "dépenses")
            plans += expenses_of(receipts, payload.entree, ("E",), "entrées")
        results = sorted((result for plan in plans for result in plan["results"]), key=lambda result: result["index"])
        saved = 0
        if payload.apply:
            login = str(user.get("sub") or "")
            for plan in plans:
                if not plan["ok"]:
                    continue
                if "group" in plan:
                    _save_payment(db, plan, login)
                else:
                    _save_expense(db, plan, login)
                saved += 1
            db.commit()
        else:
            db.rollback()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Impossible d’enregistrer les lignes importées. Rien n’a été enregistré.") from exc
    count = lambda status: sum(1 for result in results if result["statut"] == status)  # noqa: E731
    return {"lignes": results, "nouveau": count("nouveau"), "existe": count("existe"), "ignore": count("ignore"), "corrige": count("corrige"),
            "enregistre": payload.apply, "operations": saved}
