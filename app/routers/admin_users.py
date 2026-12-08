from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import login_security
from app.auth import hash_password, require_admin
from app.database import get_db
from app.agences import lieu_of
from app.routers.auth import users_table


router = APIRouter(prefix="/api/admin/users", tags=["Administration des utilisateurs"], dependencies=[Depends(require_admin)])


class UserCreate(BaseModel):
    username: str = Field(min_length=1, max_length=25)
    password: str = Field(min_length=1, max_length=256)
    lieu: str | None = Field(default=None, max_length=255)
    code_depot: str = Field(default="01", min_length=1, max_length=3)
    email: str | None = Field(default=None, max_length=254)


class UserUpdate(BaseModel):
    password: str | None = Field(default=None, min_length=1, max_length=256)
    lieu: str | None = Field(default=None, max_length=255)
    # True: the account is archived (kept, but it can no longer log in); False: reactivated.
    archive: bool | None = None
    # the address the login codes are sent to ("" removes it)
    email: str | None = Field(default=None, max_length=254)


def _is_admin_name(name: str) -> bool:
    return name.strip().casefold() == "admin"


@router.get("")
def list_users(db: Session = Depends(get_db)) -> dict[str, list[dict[str, Any]]]:
    login_security.ensure_tables(db)
    table = users_table(db)
    try:
        rows = db.execute(select(table).where(table.c.Nom_Utilisateur.is_not(None)).order_by(table.c.Nom_Utilisateur)).mappings().all()
        devices = login_security.device_count(db)
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Impossible de charger les utilisateurs.") from exc
    return {"items": [{"username": str(row["Nom_Utilisateur"]), "lieu": row["lieu"], "code_depot": row.get("Code_Depot"),
                       "archive": bool(row.get("archive")), "email": row.get("email") or "",
                       "appareils": devices.get(str(row["Nom_Utilisateur"]).lower(), 0)} for row in rows]}


@router.post("/{username}/reset-devices")
def reset_user_devices(username: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Every browser of the user asks the email code again at its next connection."""
    return {"username": username, "appareils": login_security.reset_devices(db, username)}


@router.post("", status_code=201)
def create_user(payload: UserCreate, db: Session = Depends(get_db)) -> dict[str, Any]:
    table = users_table(db)
    username = payload.username.strip()
    if not username:
        raise HTTPException(status_code=422, detail="Le nom d'utilisateur est obligatoire.")
    email = (payload.email or "").strip()
    if email and not login_security.valid_email(email):
        raise HTTPException(status_code=422, detail="L’email n’est pas valide.")
    login_security.ensure_tables(db)
    table = users_table(db)
    try:
        if db.execute(select(table.c.Nom_Utilisateur).where(table.c.Nom_Utilisateur == username).limit(1)).first() is not None:
            raise HTTPException(status_code=409, detail="Ce nom d'utilisateur existe déjà.")
        db.execute(insert(table).values(Code_Depot=payload.code_depot, Nom_Utilisateur=username, ModP=hash_password(payload.password), lieu=lieu_of(payload.lieu),
                                        **({"email": email} if "email" in table.c else {})))
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Impossible de créer l'utilisateur.") from exc
    return {"username": username, "lieu": lieu_of(payload.lieu)}


@router.put("/{username}")
def update_user(username: str, payload: UserUpdate, db: Session = Depends(get_db)) -> dict[str, Any]:
    table = users_table(db)
    values: dict[str, Any] = {}
    if payload.password is not None:
        values["ModP"] = hash_password(payload.password)
    if "lieu" in payload.model_fields_set:
        values["lieu"] = lieu_of(payload.lieu)  # the user's agency: Tunis or Hammamet (Tunis when it names none)
    if payload.archive is not None:
        if _is_admin_name(username):
            raise HTTPException(status_code=400, detail="Le compte administrateur ne peut pas être archivé.")
        if "archive" not in table.c:
            raise HTTPException(status_code=503, detail="L’archivage n’est pas disponible sur cette base.")
        values["archive"] = payload.archive
    if payload.email is not None:
        email = payload.email.strip()
        if email and not login_security.valid_email(email):
            raise HTTPException(status_code=422, detail="L’email n’est pas valide.")
        login_security.ensure_tables(db)
        table = users_table(db)
        values["email"] = email or None
    if not values:
        raise HTTPException(status_code=422, detail="Aucune modification fournie.")
    try:
        result = db.execute(update(table).where(table.c.Nom_Utilisateur == username).values(**values))
        if result.rowcount == 0:
            db.rollback()
            raise HTTPException(status_code=404, detail="Utilisateur introuvable.")
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Impossible de modifier l'utilisateur.") from exc
    return {"username": username}


@router.delete("/{username}", status_code=204)
def delete_user(username: str, db: Session = Depends(get_db)) -> None:
    if _is_admin_name(username):
        raise HTTPException(status_code=400, detail="Le compte administrateur ne peut pas être supprimé.")
    table = users_table(db)
    try:
        result = db.execute(delete(table).where(table.c.Nom_Utilisateur == username))
        if result.rowcount == 0:
            db.rollback()
            raise HTTPException(status_code=404, detail="Utilisateur introuvable.")
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Impossible de supprimer l'utilisateur.") from exc
