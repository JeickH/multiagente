import logging

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from .database import Base, engine
from .errores import validacion_sin_eco
from .routers import auth, usuario, mensajes, campanas, bots, teams, meta_webhook, internal, landing, contacts, templates, campaigns, twilio_webhook, citas, instagram, mascotas, pagos, supervision, agendamientos, pedidos, demo, admin_demos, meta_ads, reportes_semanales, tiktok

# #255: los logs de la app (p. ej. `llm_decision ...` del motor de bots) van a
# nivel INFO. Sin esto el root logger queda en WARNING y las decisiones del
# LLM no se ven en CloudWatch/docker logs.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

Base.metadata.create_all(bind=engine)

app = FastAPI(title="Multiagente API", version="1.0.0")

app.add_exception_handler(RequestValidationError, validacion_sin_eco)


@app.on_event("startup")
async def _hilos_del_threadpool() -> None:
    """Hilos para los endpoints síncronos (#635). Por defecto los 40 de anyio;
    en modo convención se suben con `APP_HILOS` para que las demos (que esperan
    a Bedrock en un hilo) no dejen sin hilos a los webhooks de los clientes."""
    import os

    import anyio.to_thread

    try:
        hilos = int(os.getenv("APP_HILOS", "") or 0)
    except ValueError:
        hilos = 0
    if hilos > 0:
        anyio.to_thread.current_default_thread_limiter().total_tokens = min(hilos, 200)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(usuario.router)
app.include_router(mensajes.router)
app.include_router(campanas.router)
app.include_router(bots.router)
app.include_router(teams.router)
app.include_router(meta_webhook.router)
app.include_router(twilio_webhook.router)
app.include_router(internal.router)
app.include_router(landing.router)
app.include_router(citas.router)
app.include_router(contacts.router)
app.include_router(templates.router)
app.include_router(campaigns.router)
app.include_router(instagram.router)
app.include_router(mascotas.router)
app.include_router(pagos.router)
app.include_router(supervision.router)
app.include_router(agendamientos.router)
app.include_router(pedidos.router)
app.include_router(demo.router)
app.include_router(admin_demos.router)
app.include_router(meta_ads.router)
app.include_router(reportes_semanales.router)
app.include_router(tiktok.router)
