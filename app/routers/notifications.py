"""Notifications (the bell of the workspace): the latest actions of dbo."TMouchard".

The administrator is notified of every user's actions; any other user only of their own. What a user has
already seen is kept in dbo."TNotifLu" (the last "N" seen), so the unread count follows them on any computer.
"""
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth import require_current_user
from app.database import get_db
from app.routers.access import is_admin

router = APIRouter(prefix="/api/notifications", tags=["Notifications"])

SEEN_DDL = """
    CREATE TABLE IF NOT EXISTS dbo."TNotifLu" (
        "Nom_Utilisateur" varchar(50) PRIMARY KEY,
        "Dernier_N" integer NOT NULL DEFAULT 0
    )
"""
_ready = False


def _ensure(db: Session) -> None:
    global _ready
    if not _ready:
        db.execute(text(SEEN_DDL))
        db.commit()
        _ready = True


def _scope(user: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """SQL condition limiting the history to what this user is notified of."""
    if is_admin(user):
        return "TRUE", {}
    return "LOWER(TRIM(utilisateur)) = LOWER(TRIM(:me))", {"me": str(user["sub"])}


def _last_seen(db: Session, name: str, scope: str, params: dict[str, Any]) -> int:
    row = db.execute(text('SELECT "Dernier_N" FROM dbo."TNotifLu" WHERE "Nom_Utilisateur" = :u'), {"u": name}).first()
    if row:
        return int(row[0])
    # First time: the past history is not "new"; only what happens from now on is.
    latest = db.execute(text(f'SELECT COALESCE(MAX("N"), 0) FROM dbo."TMouchard" WHERE {scope}'), params).scalar() or 0
    db.execute(text('INSERT INTO dbo."TNotifLu" ("Nom_Utilisateur", "Dernier_N") VALUES (:u, :n) ON CONFLICT DO NOTHING'), {"u": name, "n": latest})
    db.commit()
    return int(latest)


@router.get("")
def my_notifications(
    limit: int = Query(default=30, ge=1, le=100),
    user: dict[str, Any] = Depends(require_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    _ensure(db)
    name = str(user["sub"])
    scope, params = _scope(user)
    seen = _last_seen(db, name, scope, params)
    unread = db.execute(text(f'SELECT COUNT(*) FROM dbo."TMouchard" WHERE {scope} AND "N" > :seen'), {**params, "seen": seen}).scalar()
    rows = db.execute(
        text(f'SELECT "N" AS n, utilisateur, "Mvt" AS mvt, dmvt, "Hmvt" AS hmvt, design, code FROM dbo."TMouchard" WHERE {scope} ORDER BY "N" DESC LIMIT :limit'),
        {**params, "limit": limit},
    ).mappings().all()
    items = [{
        "n": row["n"], "utilisateur": row["utilisateur"], "mvt": row["mvt"], "design": row["design"], "code": row["code"], "unread": row["n"] > seen,
        "date": row["dmvt"].date().isoformat() if row["dmvt"] else None,
        "heure": row["hmvt"].strftime("%H:%M") if row["hmvt"] else None,
    } for row in rows]
    return {"unread": unread, "items": items}


# Clients to complete (administrator): the clients that have
#  - missing coordonnées: no address, no city or no postal code (neither at home nor at the office), or no phone at all
#    (home or office). The email is not required: most clients of the agency have none;
#  - no police at all;
#  - no quittance at all (neither in their code nor on one of their polices).
# A client lacking several is counted once in the total.
# What counts as filled comes from Render's data: phones are often typed with spaces ("50 932 532"), and the old software
# left "." or "neant" where there was nothing. A phone is one field with at least 6 digits, not all the same ("000000").
_ITEMS = "jsonb_array_elements(CASE WHEN jsonb_typeof(to_jsonb(k)->'{json}') = 'array' THEN to_jsonb(k)->'{json}' ELSE '[]'::jsonb END)"
_IS_PHONE = r"(LENGTH(REGEXP_REPLACE(COALESCE({v}, ''), '[^0-9]', '', 'g')) >= 6 AND REGEXP_REPLACE(COALESCE({v}, ''), '[^0-9]', '', 'g') !~ '^(.)\1*$')"


def _any_contact(check: str, cols: str, json: str) -> str:
    """True when one of the old columns, or one entry of the saved list, passes the check."""
    columns = f"EXISTS (SELECT 1 FROM UNNEST(ARRAY[{cols}]::text[]) AS c(v) WHERE {check.format(v='c.v')})"
    saved = f"EXISTS (SELECT 1 FROM {_ITEMS.format(json=json)} AS e(item) WHERE {check.format(v=chr(40) + 'e.item->>' + chr(39) + 'value' + chr(39) + chr(41))})"
    return f"({columns} OR {saved})"


def _empty(col: str) -> str:
    """Nothing but punctuation or spaces: "." counts as empty (codes such as "00" do not)."""
    return f"COALESCE({col}, '') !~ '[[:alnum:]]'"


def _no_place(col: str) -> str:
    """An address or a city: also empty when the old software left "0" or "neant"."""
    return f"({_empty(col)} OR LOWER(TRIM({col})) IN ('0', 'neant', 'néant'))"


PHONE_HOME = _any_contact(_IS_PHONE, "k.tel, k.tel1, k.tel2, k.tel3, k.mobile, k.tel_contact", "telephones_domicile")
PHONE_OFFICE = _any_contact(_IS_PHONE, "k.tel_b, k.tel_b2, k.tel_b3, k.tel_b4", "telephones_bureau")
# An email: something@something.something, in the old columns or the saved lists (home or office).
_IS_MAIL = r"(COALESCE({v}, '') ~* '^[^@\s]+@[^@\s]+\.[^@\s]+$')"
EMAIL_ANY = (
    "(" + _any_contact(_IS_MAIL, "k.adresse_email, k.email1, k.email2, k.email3, k.emailb2, k.emailb3", "emails_domicile")
    + " OR " + _any_contact(_IS_MAIL, "NULL", "emails_bureau") + ")"
)

INCOMPLETE_SQL = f"""
    WITH pol AS (SELECT DISTINCT TRIM(p.code_client) AS code FROM dbo."TPolice" p
    ), pol_reel AS (
        -- « Aucune quittance » is a real anomaly only for a police that must have one:
        -- not a fleet police (555/666/777/888/999, their quittances are not kept on them),
        -- not a police of before 2000 (the old app kept no quittances then: 2000+ polices have one at 99 %)
        SELECT DISTINCT TRIM(p.code_client) AS code FROM dbo."TPolice" p
        WHERE LEFT(TRIM(p.num_int), 3) NOT IN ('555', '666', '777', '888', '999')
          AND (p.effet IS NULL OR p.effet >= DATE '2000-01-01')
    ), quit AS (
        SELECT TRIM(q.code_client) AS code FROM dbo."TQuittance" q
        UNION
        SELECT TRIM(p.code_client) FROM dbo."TPolice" p WHERE TRIM(p.num_int) IN (SELECT TRIM(num_int) FROM dbo."TQuittance")
    ), c AS (
        SELECT TRIM(k.code_client) AS code_client, TRIM(k.nom_client) AS nom_client, k.date_creation::date AS date_creation,
               ARRAY_REMOVE(ARRAY[
                   CASE WHEN {_no_place('k.adresse')} AND {_no_place('k.adresse_b')} THEN 'adresse' END,
                   CASE WHEN {_no_place('k.ville')} AND {_no_place('k.ville_b')} THEN 'ville' END,
                   CASE WHEN COALESCE(k.cp, 0) = 0 AND COALESCE(k.cp_b, 0) = 0 THEN 'code postal' END,
                   CASE WHEN NOT ({PHONE_HOME} OR {PHONE_OFFICE}) THEN 'téléphone' END
               ], NULL) AS coordonnees,
               pol.code IS NULL AS sans_police, pol_reel.code IS NOT NULL AND quit.code IS NULL AS sans_quittance,
               -- the email is not one of the coordonnées required: only its own filter « Sans email » lists it
               NOT {EMAIL_ANY} AS sans_email
        FROM dbo."TClient" k
        LEFT JOIN pol ON pol.code = TRIM(k.code_client)
        LEFT JOIN pol_reel ON pol_reel.code = TRIM(k.code_client)
        LEFT JOIN quit ON quit.code = TRIM(k.code_client)
    )
    SELECT * FROM c
    WHERE CARDINALITY(coordonnees) > 0 OR sans_police OR sans_quittance OR sans_email
    ORDER BY CASE WHEN code_client ~ '^[0-9]+$' THEN CAST(code_client AS bigint) END DESC NULLS LAST, code_client
"""


@router.get("/clients-incomplets")
def incomplete_clients(
    limit: int = Query(default=50, ge=1, le=200),
    q: str = Query(default="", max_length=100),  # code or name of a client; the counters stay those of the whole list
    # Module "Clients à compléter": one kind of gap only, the next pages, and every entry of each client
    categorie: str = Query(default="", pattern="^(|coordonnees|sans_police|sans_quittance)$"),
    # one missing coordonnée only: adresse, ville, code postal, téléphone
    manque: str = Query(default="", pattern="^(|adresse|ville|code postal|téléphone|email)$"),
    offset: int = Query(default=0, ge=0),
    # "Entre deux dates": the clients created (date de création) between them, both days included; the counters too
    date_debut: date | None = None,
    date_fin: date | None = None,
    user: dict[str, Any] = Depends(require_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if not is_admin(user):
        raise HTTPException(status_code=403, detail="Accès réservé à l'administrateur.")
    if date_debut and date_fin and date_debut > date_fin:
        raise HTTPException(status_code=422, detail="La date de début doit précéder la date de fin.")
    every = db.execute(text(INCOMPLETE_SQL)).mappings().all()
    if date_debut or date_fin:
        every = [row for row in every if row["date_creation"] is not None
                 and (date_debut is None or row["date_creation"] >= date_debut) and (date_fin is None or row["date_creation"] <= date_fin)]
    # the clients to complete (a coordonnée, a police or a quittance missing); « Sans email »: every client without one
    rows = [row for row in every if row["coordonnees"] or row["sans_police"] or row["sans_quittance"]]
    # Every word typed must be in the code or the name, in any order; the exact code comes first.
    search = q.strip().lower()
    found = [row for row in (every if manque == "email" else rows) if all(word in f'{row["code_client"]} {row["nom_client"] or ""}'.lower() for word in search.split())]
    if categorie and manque != "email":  # « Sans email » comes as coordonnees:email: every client without one
        found = [row for row in found if row[categorie]]
    if manque == "email":
        found = [row for row in found if row["sans_email"]]
    elif manque:
        found = [row for row in found if manque in row["coordonnees"]]
    found.sort(key=lambda row: row["code_client"].lower() != search)
    items = []
    for row in found[offset:offset + limit]:
        manques = list(row["coordonnees"]) + (["email"] if manque == "email" else [])
        if row["sans_police"]:
            manques.append("aucune police")
        if row["sans_quittance"]:
            manques.append("aucune quittance")
        items.append({
            "code_client": row["code_client"], "nom_client": row["nom_client"], "manques": manques,
            "date_creation": row["date_creation"].isoformat() if row["date_creation"] else None,
            "details": {
                "coordonnees": list(row["coordonnees"]), "sans_police": bool(row["sans_police"]),
                "sans_quittance": bool(row["sans_quittance"]),
            },
        })
    return {
        "total": len(rows),
        "found": len(found),
        "coordonnees": sum(1 for row in rows if row["coordonnees"]),
        "sans_police": sum(1 for row in rows if row["sans_police"]),
        "sans_quittance": sum(1 for row in rows if row["sans_quittance"]),
        "manques": {**{name: sum(1 for row in rows if name in row["coordonnees"]) for name in ("adresse", "ville", "code postal", "téléphone")},
                    "email": sum(1 for row in every if row["sans_email"])},
        "items": items,
    }


@router.put("/lu")
def mark_read(user: dict[str, Any] = Depends(require_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Everything up to now has been seen."""
    _ensure(db)
    scope, params = _scope(user)
    latest = db.execute(text(f'SELECT COALESCE(MAX("N"), 0) FROM dbo."TMouchard" WHERE {scope}'), params).scalar() or 0
    db.execute(
        text(
            'INSERT INTO dbo."TNotifLu" ("Nom_Utilisateur", "Dernier_N") VALUES (:u, :n) '
            'ON CONFLICT ("Nom_Utilisateur") DO UPDATE SET "Dernier_N" = GREATEST(dbo."TNotifLu"."Dernier_N", :n)'
        ),
        {"u": str(user["sub"]), "n": latest},
    )
    db.commit()
    return {"unread": 0}
