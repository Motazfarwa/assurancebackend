"""« Montant à payer » of a quittance: the amount asked of the client on its mémoire de règlement instead of the solde of
the quittance (a part of it only, agreed with the client). It changes nothing else: the solde, the état des impayés, the
règlements and the comptabilité keep the quittance's own amounts.

Kept in its own table dbo."TQuittanceAPayer" (created on first use), not in TQuittance, which is synced from the legacy
.BAK. On the mémoire it is never more than the solde still owed (a quittance partly paid since keeps the smaller one).
"""
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

TABLE = 'dbo."TQuittanceAPayer"'
DDL = f"""
    CREATE TABLE IF NOT EXISTS {TABLE} (
        num_quittance varchar(20) PRIMARY KEY,
        montant numeric(14, 3) NOT NULL,
        modifie_par varchar(50),
        modifie_le timestamp NOT NULL DEFAULT now()
    )
"""
_ready = False


def ensure_table(db: Session) -> None:
    global _ready  # noqa: PLW0603
    if not _ready:
        db.execute(text(DDL))
        db.commit()
        _ready = True


def amounts_of(db: Session, numbers: list[str]) -> dict[str, float]:
    """The montant à payer of each quittance that has one."""
    clean = [number.strip() for number in numbers if number and number.strip()]
    if not clean:
        return {}
    ensure_table(db)
    rows = db.execute(text(f"SELECT TRIM(num_quittance) AS n, montant FROM {TABLE} WHERE TRIM(num_quittance) = ANY(:n)"), {"n": clean}).all()
    return {row.n: round(float(row.montant), 3) for row in rows}


def set_amount(db: Session, num_quittance: str, montant: float | None, user: dict[str, Any]) -> None:
    """Saves the montant à payer (none or 0: taken away, the mémoire shows the solde again). It must be positive and not
    more than the solde of the quittance."""
    number = num_quittance.strip()
    ensure_table(db)
    if montant is None or round(montant, 3) == 0:
        db.execute(text(f"DELETE FROM {TABLE} WHERE TRIM(num_quittance) = :n"), {"n": number})
        db.commit()
        return
    if montant < 0:
        raise HTTPException(status_code=422, detail="Le montant à payer ne peut pas être négatif.")
    solde = db.execute(text('SELECT solde_quittance FROM dbo."TQuittance" WHERE TRIM(num_quittance) = :n LIMIT 1'), {"n": number}).scalar()
    if solde is None:
        raise HTTPException(status_code=404, detail="Quittance introuvable.")
    if round(montant, 3) > round(float(solde), 3):
        raise HTTPException(status_code=422, detail=f"Le montant à payer ({montant:.3f}) ne peut pas dépasser le solde de la quittance ({float(solde):.3f}).")
    db.execute(text(f"""
        INSERT INTO {TABLE} (num_quittance, montant, modifie_par, modifie_le) VALUES (:n, :m, :u, :t)
        ON CONFLICT (num_quittance) DO UPDATE SET montant = EXCLUDED.montant, modifie_par = EXCLUDED.modifie_par, modifie_le = EXCLUDED.modifie_le
    """), {"n": number, "m": round(montant, 3), "u": str(user.get("sub") or "")[:50], "t": datetime.now()})
    db.commit()


def for_memoire(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows of a mémoire: a quittance with a montant à payer is asked for that amount (never more than its solde)."""
    out = []
    for row in rows:
        due = row.get("montant_a_payer")
        if due is not None and float(due) > 0:
            row = {**row, "solde": round(min(float(due), float(row.get("solde") or 0)), 3)}
        out.append(row)
    return out
