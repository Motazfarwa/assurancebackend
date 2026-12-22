"""The WhatsApp robots: each agency's WhatsApp account, linked to the server like WhatsApp Web (library neonize), sends the
mémoires de règlement of its users directly, free of charge.

This is not the official WhatsApp API: WhatsApp may block a number that is linked (use a number kept for this), and the
link may stop working when WhatsApp changes. The administrator links each agency's number once (QR code or code by phone
number); the sessions are kept in the database, so the robots reconnect alone when the server restarts.

One robot per agency (app.agences.AGENCES), all in the same session store. dbo."TWhatsappRobot" (app table) keeps the
number linked for each agency: a robot resumes the session of its own number, never another agency's. The number linked
before the agencies were told apart is the Tunis one.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.agences import AGENCES, DEFAULT_AGENCE
from app.config import settings

logger = logging.getLogger("app.whatsapp_robot")

DEVICE_NAME = "agence-memoire"
QR_EXPIRES_AFTER = 60  # seconds: WhatsApp stops renewing the QR code after about a minute without a scan
STUCK_AFTER = 45  # seconds without QR code nor connection: the start is stuck (a saved session WhatsApp no longer answers)
LINKS_DDL = """
CREATE TABLE IF NOT EXISTS dbo."TWhatsappRobot" (
    agence varchar(20) PRIMARY KEY, numero varchar(20) NOT NULL, update_date timestamp NOT NULL DEFAULT now()
)
"""
_local_links: dict[str, str] = {}  # without a database (local SQLite store): the numbers linked, for this run only


def _digits(value: Any) -> str:
    """The phone number a WhatsApp id starts with (21693893000:12 -> 21693893000)."""
    found = re.match(r"\d+", str(value or ""))
    return found.group(0) if found else ""


def session_store() -> str:
    """Where whatsmeow keeps the sessions: a postgres:// URL (the app's database by default), or a SQLite file."""
    if settings.whatsapp_robot_database_url:
        return settings.whatsapp_robot_database_url
    if settings.database_url and settings.database_url.startswith("postgres"):
        return make_url(settings.database_url).set(drivername="postgres").render_as_string(hide_password=False)
    return str(Path(__file__).resolve().parent.parent / "whatsapp_robot.sqlite3")


def _engine() -> Any:
    from app.database import engine
    return engine


def links() -> dict[str, str]:
    """agence -> the number linked for it."""
    engine = _engine()
    if engine is None:
        return dict(_local_links)
    try:
        with engine.begin() as connection:
            connection.execute(text(LINKS_DDL))
            return {str(row[0]).strip(): str(row[1]).strip() for row in connection.execute(text('SELECT agence, numero FROM dbo."TWhatsappRobot"'))}
    except Exception as exc:  # noqa: BLE001 - no link readable: the robots are simply not started
        logger.warning("WhatsApp robot: links not readable: %s", exc)
        return dict(_local_links)


def _save_link(agence: str, numero: str | None) -> None:
    if numero:
        _local_links[agence] = numero
    else:
        _local_links.pop(agence, None)
    engine = _engine()
    if engine is None:
        return
    try:
        with engine.begin() as connection:
            connection.execute(text(LINKS_DDL))
            if numero:
                connection.execute(text(
                    'INSERT INTO dbo."TWhatsappRobot" (agence, numero) VALUES (:a, :n) '
                    "ON CONFLICT (agence) DO UPDATE SET numero = EXCLUDED.numero, update_date = now()"), {"a": agence, "n": numero})
            else:
                connection.execute(text('DELETE FROM dbo."TWhatsappRobot" WHERE agence = :a'), {"a": agence})
    except Exception as exc:  # noqa: BLE001
        logger.warning("WhatsApp robot %s: link not saved: %s", agence, exc)


def _stored_numbers() -> list[str]:
    """The numbers that have a session in the store (postgres store only)."""
    store = session_store()
    engine = _engine()
    if not store.startswith("postgres") or engine is None:
        return []
    try:
        with engine.connect() as connection:
            if connection.execute(text("SELECT to_regclass('public.whatsmeow_device')")).scalar() is None:
                return []
            return [number for number in (_digits(row[0]) for row in connection.execute(text("SELECT jid FROM public.whatsmeow_device"))) if number]
    except Exception as exc:  # noqa: BLE001
        logger.warning("WhatsApp robot: sessions not readable: %s", exc)
        return []


def _legacy_number(known: dict[str, str]) -> str | None:
    """The number linked before the agencies were told apart (a session no agency has): the Tunis one."""
    claimed = set(known.values())
    return next((number for number in _stored_numbers() if number not in claimed), None)


def has_session(agence: str = DEFAULT_AGENCE) -> bool:
    """A number has been linked for the agency before (its robot can reconnect without a QR code)."""
    known = links()
    if agence in known:
        return True
    if agence != DEFAULT_AGENCE:
        return False
    store = session_store()
    if not store.startswith("postgres"):
        return Path(store).exists() and not known
    return _legacy_number(known) is not None


def _forget_session(number: str) -> None:
    """Drops a number's saved session from the store, as whatsmeow does when a device is deleted (its keys go with it,
    ON DELETE CASCADE). The number must be linked again by QR code."""
    engine = _engine()
    if not number or engine is None or not session_store().startswith("postgres"):
        return
    try:
        with engine.begin() as connection:
            if connection.execute(text("SELECT to_regclass('public.whatsmeow_device')")).scalar() is None:
                return
            jids = [row[0] for row in connection.execute(text("SELECT jid FROM public.whatsmeow_device")) if _digits(row[0]) == number]
            for jid in jids:
                connection.execute(text("DELETE FROM public.whatsmeow_device WHERE jid = :j"), {"j": jid})
        logger.warning("WhatsApp robot: saved session of %s dropped (%d device)", number, len(jids))
    except Exception as exc:  # noqa: BLE001 - the link is forgotten anyway
        logger.warning("WhatsApp robot: session of %s not dropped: %s", number, exc)


def _own_number(client: Any) -> str | None:
    try:
        return _digits(client.get_me().JID.User) or None
    except Exception:  # noqa: BLE001 - only shown to the administrator
        return None


class Robot:
    def __init__(self, agence: str) -> None:
        self.agence = agence
        self.lock = threading.RLock()
        self.state: dict[str, Any] = {"statut": "arrete", "qr": None, "qr_le": None, "code": None, "numero": None, "erreur": None, "depuis": None}
        self.client: Any = None
        self.thread: threading.Thread | None = None

    def set(self, **values: Any) -> None:
        with self.lock:
            self.state.update(values)

    def status(self) -> dict[str, Any]:
        with self.lock:
            state = dict(self.state)
        state["actif"] = bool(self.thread and self.thread.is_alive())
        # still starting long after « Connecter »: stuck (the panel offers to reset the link)
        started = state.pop("depuis", None)
        state["bloque"] = bool(state["statut"] in ("demarrage", "reconnexion") and started and time.time() - started > STUCK_AFTER)
        state["agence"] = self.agence
        state["agence_nom"] = AGENCES[self.agence]["nom"]
        state["numero_agence"] = AGENCES[self.agence]["whatsapp"]
        return state

    def _run(self, client: Any) -> None:
        try:
            client.connect()  # blocking until stop() / logout
        except Exception as exc:  # noqa: BLE001
            logger.warning("WhatsApp robot %s stopped: %s", self.agence, exc)
            self.set(statut="erreur", erreur=str(exc)[:300], qr=None)
            return
        with self.lock:
            if self.state["statut"] not in ("deconnecte", "erreur"):
                self.state.update(statut="arrete", qr=None, code=None)

    def _new_client(self) -> Any:
        """The client of the agency's own session; without one, a client that pairs a new number (QR code)."""
        from neonize.client import ClientFactory, NewClient

        store = session_store()
        known = links()
        if self.agence == DEFAULT_AGENCE and not known and not store.startswith("postgres"):
            return NewClient(store, uuid=DEVICE_NAME)  # local SQLite store: its only session, as before
        linked = known.get(self.agence)
        number = linked or (_legacy_number(known) if self.agence == DEFAULT_AGENCE else None)
        if number:
            try:
                devices = ClientFactory.get_all_devices_from_db(store)
            except Exception as exc:  # noqa: BLE001
                if not linked and len(_stored_numbers()) == 1:
                    # the only session of the store, linked before the agencies: resumed as before
                    logger.warning("WhatsApp robot %s: sessions not listed (%s), the only one is resumed", self.agence, exc)
                    return NewClient(store, uuid=DEVICE_NAME)
                raise
            device = next((item for item in devices if _digits(item.JID.User) == number), None)
            if device is not None:
                return NewClient(store, jid=device.JID)
            # its session is gone (unlinked from the phone): the number is linked again
            _save_link(self.agence, None)
        return NewClient(store, uuid=f"{DEVICE_NAME}-{self.agence}", new_device=True)

    def start(self) -> dict[str, Any]:
        """Starts the robot (nothing if it runs): it reconnects with its saved session, or shows a QR code to link a number."""
        with self.lock:
            if self.thread and self.thread.is_alive():
                return self.status()
            try:
                from neonize.events import ConnectedEv, DisconnectedEv, LoggedOutEv, PairStatusEv
                from neonize.events import ClientOutdatedEv, ConnectFailureEv, TemporaryBanEv
            except Exception as exc:  # noqa: BLE001 - library or system library (libmagic) missing on the server
                self.set(statut="indisponible", erreur=f"La bibliothèque WhatsApp n’est pas installée sur le serveur : {exc}"[:300])
                return self.status()
            try:
                client = self._new_client()
            except Exception as exc:  # noqa: BLE001
                logger.warning("WhatsApp robot %s not started: %s", self.agence, exc)
                self.set(statut="erreur", erreur=f"Le robot n’a pas pu démarrer : {exc}"[:300])
                return self.status()

            def on_qr(_client_: Any, data: bytes) -> None:
                self.set(statut="qr", qr=data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data), qr_le=time.time(), erreur=None)

            def on_connected(connected: Any, _event: Any) -> None:
                numero = _own_number(connected) or self.state["numero"]
                self.set(statut="connecte", qr=None, code=None, erreur=None, numero=numero)
                if numero:
                    _save_link(self.agence, numero)
                logger.info("WhatsApp robot %s connected (%s)", self.agence, numero)

            def on_paired(_client_: Any, event: Any) -> None:
                try:
                    self.set(numero=_digits(event.ID.User) or self.state["numero"])
                except Exception:  # noqa: BLE001
                    pass

            def on_logged_out(_client_: Any, _event: Any) -> None:
                self.set(statut="deconnecte", numero=None, qr=None, code=None)
                _save_link(self.agence, None)
                logger.warning("WhatsApp robot %s: the number was unlinked", self.agence)

            # WhatsApp refuses the connection: said to the administrator (before, the robot stayed on « Démarrage »)
            def refused(message: str) -> None:
                logger.warning("WhatsApp robot %s: %s", self.agence, message)
                self.set(statut="erreur", erreur=message[:300], qr=None)

            def on_outdated(_client_: Any, _event: Any) -> None:
                refused("WhatsApp refuse cette version du robot (client obsolète) : mettez à jour la bibliothèque neonize sur le serveur.")

            def on_failure(_client_: Any, event: Any) -> None:
                detail = getattr(event, "Message", "") or ""
                refused(f"WhatsApp a refusé la connexion (code {getattr(event, 'Reason', '?')}){' : ' + detail if detail else ''}.")

            def on_banned(_client_: Any, event: Any) -> None:
                refused(f"Ce numéro est temporairement bloqué par WhatsApp (motif {getattr(event, 'Code', '?')}) : réessayez plus tard.")

            def on_disconnected(_client_: Any, _event: Any) -> None:
                with self.lock:
                    if self.state["statut"] == "connecte":
                        self.state.update(statut="reconnexion", depuis=time.time())

            client.qr(on_qr)
            client.event(ConnectedEv)(on_connected)
            client.event(PairStatusEv)(on_paired)
            client.event(LoggedOutEv)(on_logged_out)
            client.event(DisconnectedEv)(on_disconnected)
            client.event(ClientOutdatedEv)(on_outdated)
            client.event(ConnectFailureEv)(on_failure)
            client.event(TemporaryBanEv)(on_banned)
            self.client = client
            self.set(statut="demarrage", qr=None, code=None, erreur=None, depuis=time.time())
            self.thread = threading.Thread(target=self._run, args=(client,), daemon=True, name=f"whatsapp-robot-{self.agence}")
            self.thread.start()
        return self.status()

    def stop(self, timeout: float = 8) -> None:
        with self.lock:
            client, thread = self.client, self.thread
            self.client, self.thread = None, None
        if client is not None:
            try:
                client.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning("WhatsApp robot %s: stop failed: %s", self.agence, exc)
        if thread is not None:
            thread.join(timeout)
        self.set(statut="arrete", qr=None, code=None)

    def restart(self) -> dict[str, Any]:
        self.stop()
        return self.start()

    def wait(self, statuses: tuple[str, ...], seconds: float) -> bool:
        end = time.time() + seconds
        while time.time() < end:
            if self.state["statut"] in statuses:
                return True
            if self.state["statut"] in ("erreur", "indisponible"):
                return False
            time.sleep(0.3)
        return self.state["statut"] in statuses

    def pair_code(self, phone: str) -> str:
        """Links by phone number instead of the QR code: the code to type in WhatsApp → Appareils connectés."""
        self.start()
        if self.state["statut"] == "connecte":
            raise RuntimeError("Un numéro est déjà connecté : déconnectez-le d’abord.")
        if not self.wait(("qr",), 25):
            raise RuntimeError(self.state["erreur"] or "Le robot n’a pas pu démarrer : réessayez.")
        code = self.client.PairPhone(phone, True)
        self.set(code=code)
        return code

    def reset(self) -> dict[str, Any]:
        """Stuck start: the agency's saved session is dropped and a new link starts (a new QR code to scan). The other
        agency's session is kept."""
        known = links()
        number = known.get(self.agence) or (_legacy_number(known) if self.agence == DEFAULT_AGENCE else None)
        self.stop(timeout=5)
        _save_link(self.agence, None)
        if number and number not in {value for key, value in links().items() if key != self.agence}:
            _forget_session(number)
        logger.warning("WhatsApp robot %s: link reset (session of %s dropped)", self.agence, number or "-")
        return self.start()

    def connect_qr(self) -> dict[str, Any]:
        """« Connecter » in Administration: a QR code to scan right away. A number connected stays; otherwise any saved
        session of the agency that did not connect is dropped and a new link starts (a new number can be linked)."""
        with self.lock:
            running = bool(self.thread and self.thread.is_alive())
            fresh_qr = self.state["statut"] == "qr" and time.time() - (self.state["qr_le"] or 0) <= QR_EXPIRES_AFTER
            if running and (self.state["statut"] == "connecte" or fresh_qr):
                return self.status()
        self.reset()
        self.wait(("qr", "connecte"), 15)  # the QR code comes a few seconds after the start: shown with the answer
        return self.status()

    def logout(self) -> None:
        client = self.client
        if client is not None:
            try:
                client.logout()
            except Exception as exc:  # noqa: BLE001 - the session is dropped anyway
                logger.warning("WhatsApp robot %s: logout failed: %s", self.agence, exc)
        self.stop()
        _save_link(self.agence, None)
        self.set(statut="deconnecte", numero=None)

    def configured(self) -> bool:
        """The robot is used for the agency's mémoires: it runs, or a number was linked for the agency before."""
        return bool(self.thread and self.thread.is_alive()) or has_session(self.agence)

    def send_document(self, number: str, pdf: bytes, filename: str, caption: str) -> None:
        """The message, then the PDF under it (pièce jointe at the bottom), to the client's WhatsApp (raises when the robot
        is not connected). A caption would put the PDF above the text: the two are sent one after the other."""
        connected = False
        try:
            connected = bool(self.client is not None and self.client.is_connected)
        except Exception:  # noqa: BLE001
            connected = False
        if self.state["statut"] != "connecte" or not connected:
            # the link dropped (server restarted, connection replaced): the robot reconnects with the saved session
            if self.state["statut"] == "connecte" and not connected:
                self.restart()
            else:
                self.start()
            if not self.wait(("connecte",), 30):
                raise RuntimeError(f"le robot WhatsApp de l’agence de {AGENCES[self.agence]['nom']} n’est pas connecté (Administration → WhatsApp : scannez le QR code).")
        client = self.client
        # WhatsApp gives the account's own address for the number (many accounts are now reached by a hidden id, not by
        # number@s.whatsapp.net): a message sent to a made-up address is accepted but never delivered.
        answers = client.is_on_whatsapp(f"+{number}")
        found = next((answer for answer in answers if getattr(answer, "IsIn", False)), None)
        if found is None:
            raise RuntimeError(f"le numéro +{number} n’a pas de compte WhatsApp.")
        jid = found.JID
        if not getattr(jid, "User", ""):
            from neonize.utils import build_jid
            jid = build_jid(number)
        if caption.strip():
            client.send_message(jid, caption)
        response = client.send_document(jid, pdf, filename=filename, mimetype="application/pdf")
        logger.info("WhatsApp robot %s: mémoire sent to %s@%s (message %s)", self.agence, jid.User, jid.Server, getattr(response, "ID", "?"))


_robots: dict[str, Robot] = {key: Robot(key) for key in AGENCES}


def robot(agence: str = DEFAULT_AGENCE) -> Robot:
    return _robots[agence if agence in _robots else DEFAULT_AGENCE]


def start_if_linked() -> None:
    """At the server start: each agency's robot reconnects when a number was linked for it."""
    for item in _robots.values():
        try:
            if has_session(item.agence):
                item.start()
        except Exception as exc:  # noqa: BLE001 - never stops the server
            logger.warning("WhatsApp robot %s not started: %s", item.agence, exc)


def stop_all(timeout: float = 8) -> None:
    for item in _robots.values():
        item.stop(timeout)
