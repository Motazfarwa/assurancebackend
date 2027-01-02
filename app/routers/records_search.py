"""Search of policies and receipts across clients (filters of the "Polices du client" / "Quittances de la police" windows)."""
import re
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth import require_current_user
from app.database import get_db
from app.routers.client_records import serialize, with_display_primes
from app.routers.flotte import ACTIVE_SQL
from app.quittance_a_payer import amounts_of


router = APIRouter(prefix="/api/records", tags=["Recherche polices et quittances"], dependencies=[Depends(require_current_user)])

BRANCH_EXPRESSION = "COALESCE(NULLIF(TRIM(q.code_branche), ''), TRIM(p.code_branche))"

# Policy status as in the legacy "Liste des polices" (Tous / En vigueur / Susp. Rés. / Expirées):
# AN (affaire nouvelle) and RV (remise en vigueur) = in force (expired once its expiration date is past), SS / RE = suspended or terminated.
STATUT_SQL = {
    "vigueur": "UPPER(TRIM(p.etat)) IN ('AN', 'RV') AND (p.expiration IS NULL OR p.expiration >= CURRENT_DATE)",
    "expirees": "UPPER(TRIM(p.etat)) IN ('AN', 'RV') AND p.expiration < CURRENT_DATE",
    "susp": "UPPER(TRIM(p.etat)) IN ('SS', 'RE')",
}


def _like(value: str) -> str:
    return f"%{value.strip()}%"


@router.get("/policies")
def search_policies(
    code_client: str | None = Query(default=None, max_length=8),
    nom_client: str | None = Query(default=None, max_length=60),
    num_police: str | None = Query(default=None, max_length=20),
    statut: str | None = Query(default=None, pattern="^(tous|vigueur|susp|expirees)$"),
    # Filters of the legacy "Liste des polices": company, date d'effet between two dates, observation, order.
    code_compagnie: int | None = None,
    date_debut: date | None = None,
    date_fin: date | None = None,
    obs: str | None = Query(default=None, max_length=60),
    ordre: str = Query(default="effet", pattern="^(effet|client|police)$"),
    limit: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conditions = ["TRUE"]
    params: dict[str, Any] = {"limit": limit}
    if statut in STATUT_SQL:
        conditions.append(STATUT_SQL[statut])
    if code_compagnie is not None:
        conditions.append("p.code_compagnie = :code_compagnie")
        params["code_compagnie"] = code_compagnie
    if date_debut:
        conditions.append("p.effet >= :date_debut")
        params["date_debut"] = date_debut
    if date_fin:
        conditions.append("p.effet < :date_fin_next")
        params["date_fin_next"] = date_fin + timedelta(days=1)
    if obs and obs.strip():
        conditions.append("p.obser ILIKE :obs")
        params["obs"] = _like(obs)
    if code_client and code_client.strip():
        # The client's own policies and the fleet contracts where the client has a vehicle.
        conditions.append(
            "(TRIM(p.code_client) = :code_client OR EXISTS (SELECT 1 FROM dbo.\"TPoliceFlotte\" f "
            "WHERE TRIM(f.num_int) = TRIM(p.num_int) AND TRIM(f.code_client) = :code_client))"
        )
        params["code_client"] = code_client.strip()
    if nom_client and nom_client.strip():
        conditions.append("c.nom_client ILIKE :nom_client")
        params["nom_client"] = _like(nom_client)
    if num_police and num_police.strip():
        conditions.append("TRIM(p.num_police) ILIKE :num_police")
        params["num_police"] = _like(num_police)
    rows = db.execute(
        text(
            'SELECT p.*, TRIM(c.nom_client) AS nom_client, TRIM(co.nom_compagnie) AS nom_compagnie, '
            # Fleet: vehicles in the fleet, and (client filter) the client's vehicles when the contract is not theirs.
            f'(SELECT COUNT(*) FROM dbo."TPoliceFlotte" f WHERE TRIM(f.num_int) = TRIM(p.num_int) AND {ACTIVE_SQL}) AS nb_vehicules, '
            + ("(SELECT STRING_AGG(TRIM(f.num_imat), ', ' ORDER BY TRIM(f.ordre)) FROM dbo.\"TPoliceFlotte\" f WHERE TRIM(f.num_int) = TRIM(p.num_int) "
               "AND TRIM(f.code_client) = :code_client AND TRIM(p.code_client) <> :code_client) AS vehicules_client "
               if "code_client" in params else "NULL AS vehicules_client ")
            + 'FROM dbo."TPolice" p '
            'LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(p.code_client) '
            'LEFT JOIN dbo."TCompagnie" co ON co.code_compagnie = p.code_compagnie '
            f"WHERE {' AND '.join(conditions)} ORDER BY {POLICY_ORDERS[ordre]} LIMIT :limit"
        ),
        params,
    ).mappings().all()
    items = with_display_primes(db, [serialize(row) for row in rows])
    if "code_client" in params:
        items = _client_fleet_rows(db, params["code_client"], items)
    return {"items": items, "total": len(items)}


# The flotte prefix of the client mère (souscripteur of the police mère), as in « Préfixe flotte »: the clients mère
# found in the data by their names, then any souscripteur named after the prefix (CTFCI has no client yet).
FLOTTE_PREFIX_CLIENTS = {"1251": "999", "3681": "666", "3632": "777", "4905": "555"}
FLOTTE_PREFIX_NAMES = (("PNT", "999"), ("PNC", "666"), ("BFPME", "777"), ("CTFCI", "888"), ("EXPAT", "555"))


def flotte_prefix(code_client: Any, nom_client: Any) -> str | None:
    code = str(code_client or "").strip()
    if code in FLOTTE_PREFIX_CLIENTS:
        return FLOTTE_PREFIX_CLIENTS[code]
    words = re.findall(r"[A-Z]+", str(nom_client or "").upper())
    return next((prefix for key, prefix in FLOTTE_PREFIX_NAMES if any(word.startswith(key) if key == "EXPAT" else word == key for word in words)), None)


def _plate(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _client_fleet_rows(db: Session, code_client: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The police flotte of another souscripteur where the client has vehicles. A vehicle whose police fictive (the police
    of the same plate, the client's and en vigueur first, as in « Véhicules de la flotte ») is already listed is shown on
    that row (« Flotte … · souscripteur »); the fleet row keeps the others, as the client's police fictive: N° = flotte
    prefix of the client mère + N° police mère (999 + 012201038280), their primes (not the whole contract's), the client's
    code / nom. It goes when no vehicle is left."""
    fleets = [item for item in items if item.get("vehicules_client")]
    if not fleets:
        return items
    ids = sorted({str(item["num_int"]).strip() for item in fleets})
    vehicles = db.execute(text(
        'SELECT TRIM(f.num_int) AS num_int, TRIM(f.num_imat) AS num_imat, f.prime_net, f.commission, f.prime_total '
        f'FROM dbo."TPoliceFlotte" f WHERE TRIM(f.num_int) = ANY(:ids) AND TRIM(f.code_client) = :c AND {ACTIVE_SQL} ORDER BY TRIM(f.ordre)'
    ), {"ids": ids, "c": code_client}).mappings().all()
    digits = sorted({_plate(vehicle["num_imat"]) for vehicle in vehicles} - {""})
    fictives: dict[str, list[dict[str, Any]]] = {}
    if digits:
        for row in db.execute(text(
            "SELECT TRIM(p.num_int) AS num_int, TRIM(p.num_police) AS num_police, TRIM(p.code_client) AS code_client, "
            "REGEXP_REPLACE(COALESCE(p.num_imat, ''), '\\D', '', 'g') AS plaque, "
            "(UPPER(TRIM(p.etat)) IN ('AN', 'RV') AND (p.expiration IS NULL OR p.expiration >= CURRENT_DATE)) AS en_vigueur "
            'FROM dbo."TPolice" p '
            "WHERE REGEXP_REPLACE(COALESCE(p.num_imat, ''), '\\D', '', 'g') = ANY(CAST(:d AS text[])) AND NOT (TRIM(p.num_int) = ANY(:ids)) "
            "ORDER BY (TRIM(p.code_client) = :c) DESC, 5 DESC, p.effet DESC NULLS LAST"
        ), {"d": digits, "ids": ids, "c": code_client}).mappings().all():
            fictives.setdefault(row["plaque"], []).append(dict(row))
    name = db.execute(text('SELECT TRIM(nom_client) FROM dbo."TClient" WHERE TRIM(code_client) = :c'), {"c": code_client}).scalar() or ""
    listed = {str(item.get("num_int") or "").strip(): item for item in items if not item.get("vehicules_client")}
    dropped: set[int] = set()
    for item in fleets:
        contract = str(item["num_int"]).strip()
        flotte = {"flotte_police": item.get("num_police") or contract, "souscripteur_code": str(item.get("code_client") or "").strip(),
                  "souscripteur_nom": item.get("nom_client") or ""}
        left = []
        for vehicle in (v for v in vehicles if v["num_int"] == contract):
            fictive = (fictives.get(_plate(vehicle["num_imat"])) or [None])[0]
            own = listed.get(fictive["num_int"]) if fictive else None
            if own is not None:
                own.update(flotte, flotte_vehicules=", ".join(filter(None, [own.get("flotte_vehicules"), vehicle["num_imat"]])))
            else:
                left.append((vehicle, fictive))
        if not left:
            dropped.add(id(item))
            continue
        # the N° police fictive of the client's vehicles: the flotte prefix of the client mère + the N° of the police mère
        prefix = flotte_prefix(flotte["souscripteur_code"], flotte["souscripteur_nom"])
        total = lambda key: round(sum(float(vehicle[key] or 0) for vehicle, _ in left), 3)
        # the row is the client's (code / nom), the contract's souscripteur apart
        item.update(flotte, code_client=code_client, nom_client=name, vehicules_client=", ".join(vehicle["num_imat"] for vehicle, _ in left),
                    police_fictive=f"{prefix}{flotte['flotte_police']}" if prefix else None,
                    prime_net_aff=total("prime_net"), commission_aff=total("commission"), prime_total_aff=total("prime_total"),
                    tc_aff=None, quittance_aff=None)
    return [item for item in items if id(item) not in dropped]


POLICY_ORDERS = {
    "effet": "p.effet DESC NULLS LAST, p.num_police",
    "client": "c.nom_client, LENGTH(TRIM(p.code_client)), TRIM(p.code_client), p.effet DESC NULLS LAST",
    "police": "TRIM(p.num_police), p.effet DESC NULLS LAST",
}
# Gestion des quittances: the receipts still owed (solde > 0) or settled.
REGLEMENT_SQL = {
    "impayees": "COALESCE(q.solde_quittance, 0) > 0.0005",
    "reglees": "COALESCE(q.solde_quittance, 0) <= 0.0005",
}


@router.get("/receipts")
def search_receipts(
    code_client: str | None = Query(default=None, max_length=8),
    nom_client: str | None = Query(default=None, max_length=60),
    code_branche: str | None = Query(default=None, max_length=3),
    num_int: str | None = Query(default=None, max_length=30),
    num_quittance: str | None = Query(default=None, max_length=30),
    date_saisie: date | None = None,
    # Échéance between date_min and date_max (both days included).
    date_min: date | None = None,
    date_max: date | None = None,
    code_compagnie: int | None = None,
    num_police: str | None = Query(default=None, max_length=30),
    reglement: str | None = Query(default=None, pattern="^(tous|impayees|reglees)$"),
    limit: int = Query(default=200, ge=1, le=2000),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conditions = ["TRUE"]
    params: dict[str, Any] = {"limit": limit}
    if reglement in REGLEMENT_SQL:
        conditions.append(REGLEMENT_SQL[reglement])
    if code_compagnie is not None:
        conditions.append("p.code_compagnie = :code_compagnie")
        params["code_compagnie"] = code_compagnie
    if num_police and num_police.strip():
        conditions.append("(TRIM(p.num_police) ILIKE :num_police OR TRIM(q.num_int) ILIKE :num_police)")
        params["num_police"] = _like(num_police)
    if date_min:
        conditions.append("q.echeance >= :date_min")
        params["date_min"] = date_min
    if date_max:
        conditions.append("q.echeance < :date_after")
        params["date_after"] = date_max + timedelta(days=1)
    if date_saisie:
        conditions.append("q.date_saisie >= :date_saisie AND q.date_saisie < :date_saisie_next")
        params["date_saisie"] = date_saisie
        params["date_saisie_next"] = date_saisie + timedelta(days=1)
    if num_quittance and num_quittance.strip():
        conditions.append("TRIM(q.num_quittance) ILIKE :num_quittance")
        params["num_quittance"] = _like(num_quittance)
    if num_int and num_int.strip():
        conditions.append("TRIM(q.num_int) = :num_int")
        params["num_int"] = num_int.strip()
    if code_client and code_client.strip():
        conditions.append("TRIM(q.code_client) = :code_client")
        params["code_client"] = code_client.strip()
    if nom_client and nom_client.strip():
        conditions.append("c.nom_client ILIKE :nom_client")
        params["nom_client"] = _like(nom_client)
    if code_branche and code_branche.strip():
        conditions.append(f"{BRANCH_EXPRESSION} = :code_branche")
        params["code_branche"] = code_branche.strip()
    # The joins are on TRIM(...): row by row (nested loop) they take up to a minute on Render, hashed about a second.
    db.execute(text("SET LOCAL enable_nestloop = off"))
    rows = db.execute(
        text(
            f"SELECT q.*, TRIM(c.nom_client) AS nom_client, COALESCE(NULLIF(TRIM(p.num_police), ''), TRIM(q.num_int)) AS num_police, {BRANCH_EXPRESSION} AS branche, "
            "TRIM(co.nom_compagnie) AS nom_compagnie "
            'FROM dbo."TQuittance" q '
            'LEFT JOIN dbo."TPolice" p ON TRIM(p.num_int) = TRIM(q.num_int) '
            'LEFT JOIN dbo."TCompagnie" co ON co.code_compagnie = p.code_compagnie '
            'LEFT JOIN dbo."TClient" c ON TRIM(c.code_client) = TRIM(q.code_client) '
            f"WHERE {' AND '.join(conditions)} ORDER BY q.date_emission DESC NULLS LAST, q.num_quittance LIMIT :limit"
        ),
        params,
    ).mappings().all()
    items = [serialize(row) for row in rows]
    # the amounts to the millime: legacy rows keep doubles such as Taxe 111.75059999999999 (shown 111.751)
    for item in items:
        for key, value in item.items():
            if isinstance(value, float):
                item[key] = round(value, 3)
    sheets = _cash_sheets(db, [str(row["num_quittance"] or "").strip() for row in rows])
    due = amounts_of(db, [str(row["num_quittance"] or "") for row in rows])  # « Montant à payer » (mémoire de règlement)
    for item in items:
        item["feuille_caisse"] = sheets.get(str(item.get("num_quittance") or "").strip(), "")
        item["montant_a_payer"] = due.get(str(item.get("num_quittance") or "").strip())
    return {"items": items, "total": len(items)}


# The feuille de caisse a quittance went into: the day its client settlement lines (RDetRegCli) were declared in the
# journal d'encaissement (Date_Comptabiliser), as the feuille de caisse of a day counts them; "À déclarer" for a payment
# not declared yet. Nothing for a quittance the client has not paid anything on.
CASH_SHEETS_SQL = """
SELECT TRIM(d."Num_quitance") AS num_quittance,
       STRING_AGG(DISTINCT TO_CHAR(d."Date_Comptabiliser", 'DD/MM/YYYY'), ', ')
           FILTER (WHERE d."Comptabiliser" = 'O' AND d."Date_Comptabiliser" IS NOT NULL) AS jours,
       BOOL_OR(COALESCE(d."Comptabiliser", 'N') <> 'O' OR d."Date_Comptabiliser" IS NULL) AS a_declarer
FROM dbo."RDetRegCli" d
WHERE TRIM(d."Num_quitance") = ANY(:numbers)
GROUP BY 1
"""


def _cash_sheets(db: Session, numbers: list[str]) -> dict[str, str]:
    numbers = [number for number in numbers if number]
    if not numbers:
        return {}
    result = {}
    for row in db.execute(text(CASH_SHEETS_SQL), {"numbers": numbers}).mappings():
        parts = [part for part in (row["jours"], "À déclarer" if row["a_declarer"] else None) if part]
        result[row["num_quittance"]] = " · ".join(parts)
    return result


# ---------------------------------------------------------------------------------------------
# One quittance, as the company's printed « QUITTANCE DE PRIME »: the company and the agency (TCompagnie: name,
# address, code agent), the police and its validity (from the échéance, for the durée of the police), the client, the
# prime nette, accessoires, taxes and prime totale, and how it was paid (the client's règlements of it).
# ---------------------------------------------------------------------------------------------
def _meaningful(value: Any) -> str:
    text_value = str(value or "").strip()
    return "" if text_value in {"", ".", "0", "-"} else text_value


def _add_duration(start: date, unit: str, count: int) -> date:
    if unit == "J":
        return start + timedelta(days=count)
    months = count * (12 if unit == "A" else 1)
    month_index = start.month - 1 + months
    year, month = start.year + month_index // 12, month_index % 12 + 1
    for day in (start.day, 30, 29, 28):
        try:
            return date(year, month, day)
        except ValueError:
            continue
    return date(year, month, 28)


def _client_address(client: Any) -> str:
    """The client's address printed on the quittance: that of its « Adresse de correspondance » (Correspondant B: Bureau,
    else Domicile) with its ville; that one only a placeholder (« . », « S », « 0 »: no two letters), the other one. A
    Domicile of « . » no longer hides a real Bureau address (5 RUE EL HOUDAIBIAH TUNIS). None: empty."""
    if not client:
        return ""
    real = lambda part: bool(part and re.search(r"[^\W\d_].*[^\W\d_]", part.strip()))  # noqa: E731
    home = (client["adresse"], client["ville"])
    office = (client["adresse_b"], client["ville_b"])
    sides = (office, home) if client["correspondant"] == "B" else (home, office)
    for adresse, ville in sides:
        if real(adresse):
            return " ".join(part.strip() for part in (adresse, ville) if real(part))
    # no real address at all: the ville alone, as before
    return next((ville.strip() for _, ville in sides if real(ville)), "")


@router.get("/receipts/{num_quittance}/impression")
def receipt_print(num_quittance: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    q = db.execute(text('SELECT * FROM dbo."TQuittance" WHERE TRIM(num_quittance) = :n LIMIT 1'), {"n": num_quittance.strip()}).mappings().first()
    if q is None:
        raise HTTPException(status_code=404, detail="Quittance introuvable.")
    police = db.execute(text(
        'SELECT TRIM(num_police) AS num_police, TRIM(num_int) AS num_int, code_compagnie, duree, UPPER(TRIM("Unite")) AS unite, effet, expiration '
        'FROM dbo."TPolice" WHERE TRIM(num_int) = :i ORDER BY effet DESC NULLS LAST LIMIT 1'
    ), {"i": str(q["num_int"] or "").strip()}).mappings().first()
    company = db.execute(text(
        'SELECT TRIM(nom_compagnie) AS nom, "Adresse_Compagnie" AS adresse, "Ville_Compagnie" AS ville, "Code_Agent" AS code_agent, '
        '"Nom_Agence" AS nom_agence FROM dbo."TCompagnie" WHERE code_compagnie = :c'
    ), {"c": police["code_compagnie"] if police else None}).mappings().first() if police else None
    client = db.execute(text(
        'SELECT TRIM(code_client) AS code_client, TRIM(nom_client) AS nom_client, TRIM("Type_Client") AS type_client, '
        'TRIM("Nom") AS nom, TRIM("Prenom") AS prenom, '
        'TRIM(adresse) AS adresse, TRIM(ville) AS ville, TRIM(adresse_b) AS adresse_b, TRIM(ville_b) AS ville_b, '
        """UPPER(TRIM("Correspondant")) AS correspondant FROM dbo."TClient" WHERE TRIM(code_client) = :c LIMIT 1"""
    ), {"c": str(q["code_client"] or "").strip()}).mappings().first()
    payments = db.execute(text(
        'SELECT r.date_reg_cli::date AS date, UPPER(TRIM(r.type_reg_cli)) AS mode, TRIM(r.num_piece) AS piece, TRIM(r.code_banque) AS banque, d."Montant" AS montant '
        'FROM dbo."RDetRegCli" d JOIN dbo."TRegCli" r ON r.num_reg_cli = d."Num_reg_cli" '
        'WHERE TRIM(d."Num_quitance") = :n ORDER BY r.date_reg_cli'
    ), {"n": num_quittance.strip()}).mappings().all()
    # the pièces entered for it (Saisir pièce de règlement) not yet a règlement (en instance): their type (C chèque,
    # T traite) and N° give how it is paid when it has no règlement
    pieces = db.execute(text(
        'SELECT UPPER(TRIM(COALESCE(NULLIF(TRIM(r."TypeP"), \'\'), p.typep))) AS mode, TRIM(r."NumP") AS piece, p.datep::date AS date '
        'FROM dbo."RPiece" r LEFT JOIN dbo."TPiece" p ON TRIM(p.nump) = TRIM(r."NumP") AND TRIM(p.code_client) = TRIM(r."Code_Client") '
        'WHERE TRIM(r."Num_Quittance") = :n ORDER BY p.datep NULLS FIRST, r.create_date NULLS FIRST'
    ), {"n": num_quittance.strip()}).mappings().all()
    start = q["echeance"].date() if q["echeance"] else None
    end = None
    if start and police and police["duree"] and police["unite"] in ("A", "M", "J"):
        end = _add_duration(start, police["unite"], int(police["duree"])) - timedelta(days=1)
    plain = lambda value: round(float(value), 3) if value is not None else 0.0  # noqa: E731
    return {
        "num_quittance": str(q["num_quittance"]).strip(),
        "compagnie": {
            "nom": company["nom"] if company else "",
            # an address left as the placeholder "Adresse <compagnie>" is not printed
            "adresse": "" if not company or _meaningful(company["adresse"]).lower() == f"adresse {company['nom'] or ''}".lower().strip()
            else _meaningful(company["adresse"]),
            "ville": _meaningful(company["ville"]) if company else "",
            "code_agence": _meaningful(company["code_agent"]) if company else "",
            "nom_agence": _meaningful(company["nom_agence"]) if company else "",
        },
        "police": {"num_police": (police["num_police"] if police else "") or str(q["num_int"] or "").strip(), "tc": str(q["tc"] or "").strip(),
                   "periode": str(q["Periode"] or "").strip()},
        "validite": {"du": start.isoformat() if start else None, "au": end.isoformat() if end else None},
        "client": {
            "code_client": client["code_client"] if client else str(q["code_client"] or "").strip(),
            "nom_client": client["nom_client"] if client else "",
            "societe": bool(client and (client["type_client"] or "").upper().startswith("S")),
            # a particulier: its Nom and Prénom as on its file (an empty Prénom: the whole name is in Nom)
            "nom": _meaningful(client["nom"]) if client else "", "prenom": _meaningful(client["prenom"]) if client else "",
            # a placeholder (« S », « . », « 0 »: no two letters) is not printed
            "adresse": _client_address(client),
        },
        "montants": {
            "prime_nette": plain(q["prime_net"]), "accessoires": plain(q["frais_quit"]),
            "taxes": [plain(q["Taxe"]), plain(q["transport"]), plain(q["timbre"])],
            "prime_totale": plain(q["montant_quittance"] if q["montant_quittance"] is not None else q["prime_total"]),
            "solde": plain(q["solde_quittance"]),
        },
        "reglements": [{"date": row["date"].isoformat() if row["date"] else None, "mode": row["mode"] or "", "piece": row["piece"] or "",
                        "banque": row["banque"] or "", "montant": plain(row["montant"])} for row in payments],
        "pieces": [{"date": row["date"].isoformat() if row["date"] else None, "mode": row["mode"] or "", "piece": row["piece"] or ""}
                   for row in pieces],
        "date_reglement": q["Date_Reglement"].date().isoformat() if q["Date_Reglement"] else None,
    }
