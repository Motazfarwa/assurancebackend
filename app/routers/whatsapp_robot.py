"""Administration → WhatsApp: links each agency's WhatsApp number to its robot, which sends the mémoires de règlement of
the agency's users. Every route takes the agency (?agence=tunis | hammamet, Tunis by default)."""
from __future__ import annotations

import re
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from app import whatsapp_robot
from app.agences import AGENCES, DEFAULT_AGENCE
from app.auth import require_admin

router = APIRouter(prefix="/api/admin/whatsapp", tags=["WhatsApp (robot)"], dependencies=[Depends(require_admin)])

QR_LIFETIME = 20  # seconds a QR code can be scanned before WhatsApp shows the next one


def _robot(agence: str = Query(default=DEFAULT_AGENCE)) -> whatsapp_robot.Robot:
    if agence not in AGENCES:
        raise HTTPException(status_code=422, detail="Agence inconnue.")
    return whatsapp_robot.robot(agence)


def _view(robot: whatsapp_robot.Robot) -> dict[str, Any]:
    state = robot.status()
    qr, image = state.pop("qr"), None
    if qr and state["statut"] == "qr":
        try:
            import segno
            image = segno.make_qr(qr).svg_data_uri(scale=6, border=2)
        except Exception:  # noqa: BLE001 - the text is still returned
            image = None
    state["qr_image"] = image
    shown = state.pop("qr_le", None)
    # WhatsApp stops renewing the QR code after about a minute: a new one is then asked for ("Nouveau QR code").
    state["qr_expire"] = bool(image and shown and time.time() - shown > QR_LIFETIME * 3)
    return state


@router.get("")
def robot_status(robot: whatsapp_robot.Robot = Depends(_robot)) -> dict[str, Any]:
    return _view(robot)


@router.post("/connecter")
async def robot_connect(robot: whatsapp_robot.Robot = Depends(_robot)) -> dict[str, Any]:
    """A QR code to scan right away (a number already connected stays connected)."""
    await run_in_threadpool(robot.connect_qr)
    return _view(robot)


@router.post("/nouveau-qr")
async def robot_new_qr(robot: whatsapp_robot.Robot = Depends(_robot)) -> dict[str, Any]:
    await run_in_threadpool(robot.restart)
    return _view(robot)


class Pairing(BaseModel):
    telephone: str = Field(min_length=8, max_length=20)


@router.post("/code")
async def robot_pair_code(payload: Pairing, robot: whatsapp_robot.Robot = Depends(_robot)) -> dict[str, Any]:
    digits = re.sub(r"\D", "", payload.telephone)
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 8:
        digits = "216" + digits
    try:
        code = await run_in_threadpool(robot.pair_code, digits)
    except Exception as exc:  # noqa: BLE001 - shown to the administrator
        raise HTTPException(status_code=502, detail=f"Code impossible à obtenir : {exc}") from exc
    return {**_view(robot), "code": code}


@router.post("/deconnecter")
async def robot_logout(robot: whatsapp_robot.Robot = Depends(_robot)) -> dict[str, Any]:
    await run_in_threadpool(robot.logout)
    return _view(robot)
