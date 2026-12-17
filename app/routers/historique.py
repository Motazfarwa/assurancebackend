"""Historique des actions (administrator): reading dbo."TMouchard", the history written by app.audit
and by the legacy software."""
import re
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.audit import DETAIL_DDL
from app.auth import require_admin
from app.database import get_db
from app.routers.auth import users_table

# How the verb written first in the design (or its move, when the design starts otherwise) is said in a sentence.
DONE = {"Consultation": "a consulté", "Ajout": "a ajouté", "Modification": "a modifié", "Suppresion": "a supprimé",
        "Impression": "a affiché ou imprimé", "Annulation": "a annulé"}
# The design without its first word; the legacy writes some of them with typing errors (« Consulation », « Consulatation »).
FIRST_WORD = re.compile(r"^(consult?[a-z]*tion|consulation|ajout|modification|suppress?ion|impression|annulation)\s+(?:(?:du|des|de la|de)\s+)?", re.IGNORECASE)
DAY = r"(\d{2}/\d{2}/\d{4})"


def describe_action(design: str, mvt: str, user: str, day: str, hour: str, names: Any) -> dict[str, Any]:
    """The description of any action, the old ones included, from what its line of history says and nothing else:
    a sentence, then the facts written in it. `names(kind, code)`: the name of a client or of a compagnie."""
    line = " ".join(str(design or "").split())
    subject = FIRST_WORD.sub("", line, count=1) if FIRST_WORD.match(line) else ""
    if mvt == "Tentative" or not subject or mvt not in DONE:
        said = f"a effectué l’action « {line} »"
    else:
        said = f"{DONE[mvt]} : {subject}"
    when = f"Le {day} à {hour}, " if day and hour else f"Le {day}, " if day else ""
    facts: list[tuple[str, str]] = [("Opération" if said.startswith("a effectué") else "Élément concerné", subject or line)]
    period = re.search(rf"\bdu {DAY} au {DAY}", line)
    if period:
        facts.append(("Période", f"le {period[1]}" if period[1] == period[2] else f"du {period[1]} au {period[2]}"))
    elif re.search(DAY, line):
        facts.append(("Date indiquée", re.search(DAY, line)[1]))
    client = re.search(r"\bclient (?:N°|Code)\s*(\w+)", line, re.IGNORECASE)
    if client:
        facts.append(("Client", " ".join(filter(None, [client[1], names("client", client[1])]))))
    company = re.search(r"\bcompagnie\s+(\d+)\b", line, re.IGNORECASE)
    if company:
        facts.append(("Compagnie", names("compagnie", company[1]) or company[1]))
    number = re.search(r"\bN°\s*(\S*\d\S*)", line)
    if number and not client:
        facts.append(("Numéro", number[1].rstrip(".;,")))
    return {"phrase": f"{when}{user} {said}" + ("" if said.endswith((".", "»")) else "."), "valeurs": [{"champ": key, "valeur": value} for key, value in facts]}


router = APIRouter(prefix="/api/historique", tags=["Historique des actions"], dependencies=[Depends(require_admin)])


@router.get("")
def list_history(
    du: date | None = None,
    au: date | None = None,
    utilisateur: str | None = Query(default=None, max_length=50),
    mvt: str | None = Query(default=None, max_length=20),
    q: str | None = Query(default=None, max_length=100),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=1000),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    du = du or date.today()
    au = au or du
    where = ['dmvt >= :du', 'dmvt < :au']
    params: dict[str, Any] = {"du": du, "au": au + timedelta(days=1), "offset": offset, "limit": limit}
    if utilisateur:
        where.append("utilisateur = :u")
        params["u"] = utilisateur
    if mvt:
        where.append('"Mvt" = :m')
        params["m"] = mvt
    if q:
        where.append("design ILIKE :q")
        params["q"] = f"%{q.strip()}%"
    clause = " AND ".join(where)
    total = db.execute(text(f'SELECT COUNT(*) FROM dbo."TMouchard" WHERE {clause}'), params).scalar()
    db.execute(text(DETAIL_DDL))
    rows = db.execute(
        text(
            f'SELECT "N" AS n, utilisateur, "Mvt" AS mvt, dmvt, "Hmvt" AS hmvt, design, code, '
            f'EXISTS (SELECT 1 FROM dbo."TMouchardDetail" d WHERE d."N" = dbo."TMouchard"."N") AS has_details FROM dbo."TMouchard" '
            f'WHERE {clause} ORDER BY dmvt DESC, "Hmvt" DESC, "N" DESC OFFSET :offset LIMIT :limit'
        ),
        params,
    ).mappings().all()
    items = [{
        "n": row["n"], "utilisateur": row["utilisateur"], "mvt": row["mvt"], "design": row["design"], "code": row["code"],
        "has_details": row["has_details"],
        "date": row["dmvt"].date().isoformat() if row["dmvt"] else None,
        "heure": row["hmvt"].strftime("%H:%M") if row["hmvt"] else None,
    } for row in rows]
    return {"total": total, "items": items}


@router.get("/{n:int}")
def history_detail(n: int, db: Session = Depends(get_db)) -> dict[str, Any]:
    """One action and what exactly was done (fields changed with their old and new values, values added or deleted)."""
    db.execute(text(DETAIL_DDL))
    row = db.execute(
        text('SELECT m."N" AS n, m.utilisateur, m."Mvt" AS mvt, m.dmvt, m."Hmvt" AS hmvt, m.design, m.code, d."Details" AS details '
             'FROM dbo."TMouchard" m LEFT JOIN dbo."TMouchardDetail" d ON d."N" = m."N" WHERE m."N" = :n'),
        {"n": n},
    ).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Action introuvable dans l’historique.")
    def names(kind: str, code: str) -> str:
        sql = ('SELECT TRIM(nom_client) FROM dbo."TClient" WHERE TRIM(code_client) = :c LIMIT 1' if kind == "client"
               else 'SELECT TRIM(nom_compagnie) FROM dbo."TCompagnie" WHERE CAST(code_compagnie AS text) = :c LIMIT 1')
        return db.execute(text(sql), {"c": code}).scalar() or ""

    return {
        "n": row["n"], "utilisateur": row["utilisateur"], "mvt": row["mvt"], "design": row["design"], "code": row["code"],
        "date": row["dmvt"].date().isoformat() if row["dmvt"] else None,
        "heure": row["hmvt"].strftime("%H:%M:%S") if row["hmvt"] else None,
        "description": describe_action(row["design"], str(row["mvt"] or "").strip(), str(row["utilisateur"] or "").strip() or "L’utilisateur",
                                       row["dmvt"].strftime("%d/%m/%Y") if row["dmvt"] else "", row["hmvt"].strftime("%H:%M:%S") if row["hmvt"] else "", names),
        "details": row["details"],
    }


@router.get("/utilisateurs")
def history_users(db: Session = Depends(get_db)) -> list[str]:
    """The users who exist now (the users table), not every name found in the legacy history."""
    table = users_table(db)
    rows = db.execute(select(table.c.Nom_Utilisateur).where(table.c.Nom_Utilisateur.is_not(None)).order_by(table.c.Nom_Utilisateur)).all()
    names = [str(row[0]).strip() for row in rows if str(row[0]).strip()]
    return list(dict.fromkeys(["Admin", *(name for name in names if name.casefold() != "admin")]))  # the administrator's actions are logged too
