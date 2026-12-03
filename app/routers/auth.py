import hmac
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import MetaData, Table, func, select, text, update
from sqlalchemy.exc import NoSuchTableError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth import ACCESS_TOKEN_LIFETIME_SECONDS, create_access_token, create_refresh_token, decode_refresh_token, hash_password, require_current_user, verify_password
from app import login_security
from app.config import settings
from app.database import get_db


router = APIRouter(prefix="/api/auth", tags=["Authentication"])


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=25)
    password: str = Field(min_length=1, max_length=256)
    # the token of a browser already verified by a code: no code asked again
    device_token: str | None = Field(default=None, max_length=200)


class CodeRequest(BaseModel):
    challenge: str = Field(min_length=1, max_length=64)
    code: str = Field(min_length=1, max_length=12)


class ChallengeRequest(BaseModel):
    challenge: str = Field(min_length=1, max_length=64)


class DeviceRequest(BaseModel):
    device_token: str = Field(min_length=1, max_length=200)


_archive_ready = False


def _ensure_archive_column(db: Session) -> None:
    """dbo.RUtilisateur_Depot."archive" (app column, kept by the .BAK syncs): an archived account stays in the table but can
    no longer log in, and is listed apart in the administration."""
    global _archive_ready
    if _archive_ready:
        return
    try:
        db.execute(text(f'ALTER TABLE "{settings.db_schema}"."{settings.db_user_table}" ADD COLUMN IF NOT EXISTS "archive" boolean NOT NULL DEFAULT false'))
        db.commit()
        _archive_ready = True
    except SQLAlchemyError:
        db.rollback()


def is_archived(row: Any) -> bool:
    return bool(dict(row).get("archive"))


def users_table(db: Session) -> Table:
    _ensure_archive_column(db)
    try:
        table = Table(settings.db_user_table, MetaData(), schema=settings.db_schema, autoload_with=db.get_bind())
    except OperationalError as exc:
        raise HTTPException(
            status_code=503,
            detail="PostgreSQL is unreachable. Check the host, port, database name, username, and password in DATABASE_URL.",
        ) from exc
    except NoSuchTableError as exc:
        raise HTTPException(
            status_code=503,
            detail=f'Table {settings.db_schema}."{settings.db_user_table}" was not found. Check DB_SCHEMA and DB_USER_TABLE.',
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Could not inspect the configured PostgreSQL user table.") from exc
    required = {"Nom_Utilisateur", "ModP", "lieu"}
    if not required.issubset(table.c.keys()):
        raise HTTPException(status_code=503, detail="La table utilisateur doit contenir Nom_Utilisateur, ModP et lieu.")
    return table


def _is_predefined_admin(username: str) -> bool:
    return username.strip().casefold() == settings.admin_username.casefold()


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=1)


def _session_payload(username: str, lieu: Any) -> dict[str, Any]:
    lieu_value = str(lieu).strip() if lieu is not None else None
    return {
        "access_token": create_access_token(username, lieu_value),
        "refresh_token": create_refresh_token(username, lieu_value),
        "token_type": "bearer",
        "expires_in": ACCESS_TOKEN_LIFETIME_SECONDS,
        "user": {"username": username, "lieu": lieu_value},
    }


@router.get("/users")
def list_login_users(lieu: str = Query(default="", max_length=255), db: Session = Depends(get_db)) -> dict[str, list[str]]:
    """Usernames for the login page, filtered by the selected lieu (agency) when given."""
    table = users_table(db)
    query = select(table.c.Nom_Utilisateur).where(table.c.Nom_Utilisateur.is_not(None))
    if "archive" in table.c:
        query = query.where(table.c.archive.is_not(True))
    if lieu.strip():
        query = query.where(func.lower(func.trim(table.c.lieu)) == lieu.strip().lower())
    try:
        rows = db.execute(query.distinct().order_by(table.c.Nom_Utilisateur)).scalars().all()
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Impossible de charger les utilisateurs.") from exc
    return {"items": [str(name) for name in rows if str(name).strip()]}

def _admin_email(db: Session) -> str:
    """The predefined administrator's email: the one of the « Journal du jour » module, else JOURNAL_REPORT_EMAIL."""
    from app.routers.journal_employe import _report_email

    return _report_email(db)


def _user_row(db: Session, username: str) -> Any:
    table = users_table(db)
    login_security.ensure_tables(db)
    return db.execute(select(table).where(table.c.Nom_Utilisateur == username).limit(1)).mappings().first()


def _second_step(db: Session, username: str, lieu: Any, email: str | None, device_token: str | None) -> dict[str, Any]:
    """After the password: a trusted browser is signed in; any other gets a code by email first."""
    trusted = login_security.trusted_user(db, device_token)
    if trusted is not None and trusted.casefold() == username.casefold():
        return {**_session_payload(username, lieu), "device_token": device_token}
    if not login_security.valid_email(email):
        raise HTTPException(status_code=403, detail="Aucun email n’est enregistré pour ce compte : demandez à l’administrateur de l’ajouter "
                                                    "(Gestion des utilisateurs) pour recevoir le code de connexion.")
    return login_security.start_challenge(db, username, str(email).strip())


@router.post("/login")
def login(credentials: LoginRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    if _is_predefined_admin(credentials.username):
        if not hmac.compare_digest(credentials.password.encode("utf-8"), settings.admin_password.encode("utf-8")):
            raise HTTPException(status_code=401, detail="Nom d'utilisateur ou mot de passe incorrect.")
        return _second_step(db, settings.admin_username, None, _admin_email(db), credentials.device_token)
    table = users_table(db)
    login_security.ensure_tables(db)
    row = db.execute(select(table).where(table.c.Nom_Utilisateur == credentials.username).limit(1)).mappings().first()
    if row is None or row["ModP"] is None:
        raise HTTPException(status_code=401, detail="Nom d'utilisateur ou mot de passe incorrect.")
    matches, needs_upgrade = verify_password(credentials.password, str(row["ModP"]))
    if not matches:
        raise HTTPException(status_code=401, detail="Nom d'utilisateur ou mot de passe incorrect.")
    if is_archived(row):
        raise HTTPException(status_code=403, detail="Ce compte est archivé : demandez à l’administrateur de le réactiver.")
    if needs_upgrade:
        try:
            db.execute(update(table).where(table.c.Nom_Utilisateur == credentials.username).values(ModP=hash_password(credentials.password)))
            db.commit()
        except SQLAlchemyError as exc:
            db.rollback()
            raise HTTPException(status_code=503, detail="Impossible de sécuriser le mot de passe. Appliquez la migration SQL fournie.") from exc
    return _second_step(db, str(row["Nom_Utilisateur"]), row["lieu"], dict(row).get("email"), credentials.device_token)


def _signed_in(db: Session, username: str) -> tuple[str, Any]:
    """The user's name and lieu, if the account may still sign in."""
    if _is_predefined_admin(username):
        return settings.admin_username, None
    row = _user_row(db, username)
    if row is None or is_archived(row):
        raise HTTPException(status_code=401, detail="Session invalide ou expirée.")
    return str(row["Nom_Utilisateur"]), row["lieu"]


@router.post("/login/verify")
def verify_login_code(payload: CodeRequest, request: Request, db: Session = Depends(get_db)) -> dict[str, Any]:
    """The code received by email: the session opens and the browser is trusted from now on."""
    username, lieu = _signed_in(db, login_security.check_code(db, payload.challenge, payload.code))
    device_token = login_security.trust_device(db, username, request.headers.get("user-agent"))
    return {**_session_payload(username, lieu), "device_token": device_token}


@router.post("/login/resend")
def resend_login_code(payload: ChallengeRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    return login_security.resend_code(db, payload.challenge)


@router.post("/device-session")
def device_session(payload: DeviceRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    """A trusted browser opened again: a new session without password nor code (refused once the admin reset it)."""
    trusted = login_security.trusted_user(db, payload.device_token)
    if trusted is None:
        raise HTTPException(status_code=401, detail="Ce navigateur n’est plus reconnu : connectez-vous.")
    username, lieu = _signed_in(db, trusted)
    return {**_session_payload(username, lieu), "device_token": payload.device_token}


@router.post("/refresh")
def refresh(payload: RefreshRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    claims = decode_refresh_token(payload.refresh_token)
    if _is_predefined_admin(str(claims["sub"])):
        return _session_payload(settings.admin_username, None)
    table = users_table(db)
    row = db.execute(select(table).where(table.c.Nom_Utilisateur == claims["sub"]).limit(1)).mappings().first()
    if row is None or is_archived(row):
        raise HTTPException(status_code=401, detail="Session invalide ou expirée.")
    return _session_payload(str(row["Nom_Utilisateur"]), row["lieu"])


@router.get("/me")
def me(user: dict[str, Any] = Depends(require_current_user)) -> dict[str, Any]:
    return {"username": user["sub"], "lieu": user.get("lieu")}
