"""The agencies of the cabinet: each sends its mémoires de règlement from its own WhatsApp number and its own email.

A user belongs to the agency of its « lieu » (Administration → Utilisateurs); a user without a known lieu is of Tunis.
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings

DEFAULT_AGENCE = "tunis"
# whatsapp: the agency's WhatsApp number (digits, with the country code), the one to link in Administration → WhatsApp
AGENCES: dict[str, dict[str, str]] = {
    "tunis": {"nom": "Tunis", "whatsapp": "21693893000"},
    "hammamet": {"nom": "Hammamet", "whatsapp": "21626746572"},
}


def agence_key(value: Any) -> str:
    """The agency a lieu (« Tunis », « Agence Hammamet »…) names; Tunis when it names none."""
    lieu = re.sub(r"[^a-z]", "", str(value or "").lower())
    for key in AGENCES:
        if key != DEFAULT_AGENCE and key in lieu:
            return key
    return DEFAULT_AGENCE


# The clients of the Hammamet agency: those whose ville is Hammamet or Mrezga, however it is written (HAMMAMET NORD,
# HAMMAMET 8050, HAMMAET, MREZGA, M'RAZGA, MREZGUA); a client of any other ville is of Tunis. Hammam-Lif, Hammam Sousse,
# Mhamdia… are not Hammamet. The ville is the mémoire's: the first address of the client's file, else its second one.
HAMMAMET_VILLE_SQL = r"(^|[^[:alpha:]])(h+a+m+a*m*e*t|m'*[[:space:]]*r[ae]z+gu?a)"
HAMMAMET_VILLE = re.compile(r"(^|[^a-z])(h+a+m+a*m*e*t|m'*\s*r[ae]z+gu?a)", re.IGNORECASE)


def agence_of_ville(ville: Any) -> str:
    """The agency of a client, from its ville."""
    return "hammamet" if HAMMAMET_VILLE.search(str(ville or "")) else DEFAULT_AGENCE


# Who sees which clients in the État des impayés and the mémoires de règlement (user names as in Administration →
# Utilisateurs, any case): the clients of both agencies, or those of one agency only.
# Names compared by their letters only (« Bouazzi M. », « BOUAZZI M », « bouazzi » are the same).
ALL_AGENCES_USERS = {"admin", "bouazzim", "bouazzi"}
AGENCE_OF_USERS = {"maym": "hammamet", "may": "hammamet", "maaouie": "tunis", "maaoui": "tunis"}


def _letters(value: Any) -> str:
    return re.sub(r"[^a-z]", "", str(value or "").lower())


def agence_of_client(client: dict[str, Any]) -> str:
    """The agency of a client: the one it is « rattaché » to in its file, else the one of its ville."""
    chosen = str(client.get("agence_rattachement") or "").strip().lower()
    return chosen if chosen in AGENCES else agence_of_ville(client.get("ville"))


def clients_restricted_to(db: Session, user: dict[str, Any]) -> str | None:
    """The agency whose clients only the user sees in the État des impayés and the mémoires de règlement: None (all the
    clients) for the administrator and Bouazzi M.; Hammamet for May M.; Tunis for Maaoui E.; for another user, Hammamet
    when its lieu is Hammamet, else all the clients."""
    name = _letters(user.get("sub"))
    if name in ALL_AGENCES_USERS:
        return None
    if name in AGENCE_OF_USERS:
        return AGENCE_OF_USERS[name]
    return "hammamet" if agence_of_user(db, user) == "hammamet" else None


def lieu_of(value: Any) -> str:
    """The lieu stored for a user: the name of its agency."""
    return AGENCES[agence_key(value)]["nom"]


def agence_of_user(db: Session, user: dict[str, Any]) -> str:
    """The agency of the signed-in user: its lieu in the users table now (a change applies without signing in again),
    else the lieu of its session."""
    try:
        lieu = db.execute(
            text(f'SELECT lieu FROM "{settings.db_schema}"."{settings.db_user_table}" WHERE "Nom_Utilisateur" = :u LIMIT 1'),
            {"u": str(user.get("sub") or "")},
        ).scalar()
    except Exception:  # noqa: BLE001 - the session's lieu is used
        db.rollback()
        lieu = None
    return agence_key(lieu if lieu is not None else user.get("lieu"))


def email_sender(agence: str) -> str | None:
    """The address the agency's emails are sent from (SMTP_FROM_<AGENCE> on the server), else the server's own."""
    return getattr(settings, f"smtp_from_{agence}", None) or settings.smtp_from or settings.smtp_user
