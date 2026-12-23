import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.auth import require_current_user
from app.routers.auth import router as auth_router
from app.routers.admin_users import router as admin_users_router
from app.routers.sinistres import router as sinistres_router
from app.routers.clients import router as clients_router
from app.routers.client_records import router as client_records_router
from app.routers.prestataires import router as prestataires_router
from app.routers.companies import router as companies_router
from app.routers.documents import router as documents_router
from app.routers.impayes import router as impayes_router
from app.routers.memoire import router as memoire_router
from app.routers.record_updates import router as record_updates_router
from app.routers import polices
from app.routers.assistant import router as assistant_router
from app.routers.bordereaux import router as bordereaux_router
from app.routers.records_search import router as records_search_router
from app.routers.cheques import router as cheques_router
from app.routers.reglements_clients import router as reglements_clients_router
from app.routers.sync_status import router as sync_status_router
from app.routers.journaux import router as journaux_router
from app.routers.ordres_virement import router as ordres_virement_router
from app.routers.ristournes import router as ristournes_router
from app.routers.frais_generaux import router as frais_generaux_router
from app.routers.messages import router as messages_router
from app.routers.banques import router as banques_router
from app.routers.access import router as access_router
from app.routers.historique import router as historique_router
from app.routers.notifications import router as notifications_router
from app.routers.police_signature import router as police_signature_router
from app.routers.controle_tables import router as controle_tables_router
from app.routers.ocr import router as ocr_router
from app.routers.flotte import router as flotte_router
from app.routers.reconciliation import router as reconciliation_router
from app.routers.journal_employe import router as journal_employe_router
from app.routers.signature import router as signature_router
from app.routers.operations_import import router as operations_import_router
from app.routers.declaration_impot import router as declaration_impot_router
from app.routers.bilan import router as bilan_router
from app.routers.verification_comptes import router as verification_comptes_router
from app.routers.declaration_employeur import router as declaration_employeur_router
from app.routers.acompte_provisionnel import router as acompte_provisionnel_router
from app.audit import audit_middleware
from app.repairs import run_repairs
from app import whatsapp_robot
from app.routers.whatsapp_robot import router as whatsapp_robot_router

# The application's own messages (readings, repairs, history) appear in the server logs; other libraries stay at warnings.
logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
logging.getLogger("app").setLevel(logging.INFO)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await run_in_threadpool(run_repairs)  # corrects data left wrong by earlier versions
    await run_in_threadpool(whatsapp_robot.start_if_linked)  # the linked WhatsApp number reconnects
    yield
    await run_in_threadpool(whatsapp_robot.stop_all, 3)


app = FastAPI(title="Assurance API", version="0.1.0", lifespan=lifespan)
app.middleware("http")(audit_middleware)  # history of the users' actions (TMouchard)
app.add_middleware(
    CORSMiddleware,
    # Sites allowed to call this API: the fixed ones below, plus CORS_ORIGINS if set on Render.
    allow_origins=list(dict.fromkeys([
        "https://assurance-pro.tn",
        "https://www.assurance-pro.tn",
        "https://assurancefrontend.onrender.com",
        "http://localhost:3000",
        "http://localhost:5173",
        *settings.cors_origins,
    ])),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(sinistres_router, dependencies=[Depends(require_current_user)])
app.include_router(clients_router)
app.include_router(client_records_router)
app.include_router(auth_router)
app.include_router(admin_users_router)
app.include_router(whatsapp_robot_router)
app.include_router(prestataires_router)
app.include_router(companies_router)
app.include_router(documents_router)
app.include_router(memoire_router)
app.include_router(impayes_router)
app.include_router(polices.router)
app.include_router(assistant_router)
app.include_router(bordereaux_router)
app.include_router(records_search_router)
app.include_router(cheques_router)
app.include_router(reglements_clients_router)
app.include_router(record_updates_router)
app.include_router(sync_status_router)
app.include_router(journaux_router)
app.include_router(ordres_virement_router)
app.include_router(ristournes_router)
app.include_router(frais_generaux_router)
app.include_router(messages_router)
app.include_router(banques_router)
app.include_router(access_router)
app.include_router(historique_router)
app.include_router(notifications_router)
app.include_router(police_signature_router)
app.include_router(controle_tables_router)
app.include_router(ocr_router)
app.include_router(flotte_router)
app.include_router(reconciliation_router)
app.include_router(journal_employe_router)
app.include_router(signature_router)
app.include_router(operations_import_router)
app.include_router(declaration_impot_router)
app.include_router(bilan_router)
app.include_router(verification_comptes_router)
app.include_router(declaration_employeur_router)
app.include_router(acompte_provisionnel_router)


@app.get("/health", tags=["Health"])
def health() -> dict[str, str]:
    return {"status": "ok"}


if settings.frontend_dir:
    # Agency (offline) server: the React build is served here, so the agency PCs only need this address.
    frontend = Path(settings.frontend_dir).resolve()
    app.mount("/static", StaticFiles(directory=frontend / "static"), name="static")

    @app.get("/{path:path}", include_in_schema=False)
    def frontend_file(path: str) -> FileResponse:
        if path.startswith(("api/", "docs", "openapi.json")):
            raise HTTPException(status_code=404)
        file = (frontend / path).resolve()
        # Files of the build (manifest, logos, OCR data...), anything else is a screen of the app.
        if path and file.is_file() and file.is_relative_to(frontend):
            return FileResponse(file)
        return FileResponse(frontend / "index.html")
else:
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

    @app.get("/", include_in_schema=False)
    def home() -> FileResponse:
        return FileResponse(Path(__file__).parent / "static" / "index.html")
