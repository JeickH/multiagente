"""Anuncios de Meta — métricas diarias por campaña y anuncio.

Por decisión del CEO (2026-12-20) solo está activo para la cuenta de Gloma:
todos los endpoints pasan por `require_gloma_account` y cualquier otra cuenta
recibe 403 aunque tenga sesión válida. Abrirlo a más cuentas es cambiar ese
portero, no el resto.

  - `GET  /meta-ads/access`       ¿esta sesión ve el módulo? (menú)
  - `GET  /meta-ads/conexion`     qué cuenta publicitaria está conectada (sin token)
  - `PUT  /meta-ads/conexion`     conectar o cambiar la cuenta (solo owner)
  - `POST /meta-ads/sincronizar`  traer ya los últimos días (solo owner)
  - `GET  /meta-ads/reporte`      el reporte de un día, con la tendencia
  - `GET  /meta-ads/hoy`          parciales de hoy, en vivo desde Meta (no se guardan)
  - `GET  /meta-ads/objetos`      campañas → conjuntos → anuncios con estado y presupuesto
  - `POST /meta-ads/acciones/estado`       activar | pausar | archivar (solo owner)
  - `POST /meta-ads/acciones/presupuesto`  subir o bajar el presupuesto diario (solo owner)
  - `GET  /meta-ads/acciones`     historial de cambios

Las acciones mueven dinero real: los controles están en
`services/meta_ads_acciones.py` (revisión de diseño de seguridad 2026-12-22).

El token nunca vuelve al cliente (regla #2): `ConexionOut` no lo tiene.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import List, Optional

from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import models
from ..dependencies import GLOMA_EMAIL, get_current_user, get_db, require_gloma_account
from ..services import meta_ads
from ..services import meta_ads_acciones as acciones

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/meta-ads", tags=["meta-ads"])

# Entre dos intentos a mano (sincronizar o guardar la conexión), salgan bien
# o mal: cada uno son llamadas a Meta. En memoria: el backend corre como una
# sola task, y un reinicio a lo sumo regala un intento.
_ESPERA_ENTRE_INTENTOS = timedelta(minutes=5)
_ultimo_intento: dict[tuple[int, str], datetime] = {}


def _frenar(team_id: int, accion: str, espera: timedelta = _ESPERA_ENTRE_INTENTOS) -> None:
    ahora = datetime.utcnow()
    antes = _ultimo_intento.get((team_id, accion))
    if antes and ahora - antes < espera:
        raise HTTPException(status_code=429, detail="Se intentó hace poco; espera unos minutos")
    _ultimo_intento[(team_id, accion)] = ahora


class AccesoOut(BaseModel):
    allowed: bool


class ConexionOut(BaseModel):
    conectada: bool
    ad_account_id: Optional[str] = None
    nombre_cuenta: Optional[str] = None
    moneda: Optional[str] = None
    activo: bool = False
    ultima_sincronizacion_at: Optional[datetime] = None
    ultimo_error: Optional[str] = None
    puede_editar: bool = False
    permite_escritura: bool = False


class ConexionIn(BaseModel):
    ad_account_id: str = Field(..., min_length=5, max_length=32)
    # Sin `min_length`/`max_length` a propósito: un 422 de Pydantic devuelve el
    # valor recibido en `input`, y aquí ese valor es el token. Se valida a mano.
    access_token: str

    def __repr__(self) -> str:  # el token no se imprime nunca (regla #1)
        return f"ConexionIn(ad_account_id={self.ad_account_id!r}, access_token=<REDACTED>)"

    __str__ = __repr__


class MetricasOut(BaseModel):
    impresiones: int = 0
    alcance: int = 0
    clics: int = 0
    clics_enlace: int = 0
    gasto: float = 0.0
    conversaciones: int = 0
    ctr: Optional[float] = None               # % de clics sobre impresiones
    cpc: Optional[float] = None               # gasto por clic
    cpm: Optional[float] = None               # gasto por mil impresiones
    costo_por_conversacion: Optional[float] = None


class AnuncioOut(MetricasOut):
    ad_id: str
    nombre: Optional[str] = None
    conjunto: Optional[str] = None


class CampanaOut(MetricasOut):
    campaign_id: str
    nombre: Optional[str] = None
    anuncios: List[AnuncioOut] = []


class DiaOut(BaseModel):
    fecha: date
    gasto: float
    impresiones: int
    clics: int
    conversaciones: int


class RecomendacionOut(BaseModel):
    ad_id: str
    anuncio: str
    campana: Optional[str] = None
    accion: str        # pausar | escalar | renovar | revisar
    motivo: str


class ReporteOut(BaseModel):
    fecha: Optional[date] = None
    moneda: Optional[str] = None
    totales: MetricasOut
    campanas: List[CampanaOut]
    tendencia: List[DiaOut]
    fechas_con_datos: List[date]
    recomendaciones: List[RecomendacionOut] = []
    # Parciales de hoy, traídos en vivo: el día no ha cerrado.
    parcial: bool = False
    # Hay filas sembradas por `scripts/ejemplo_meta_ads.py` (datos simulados).
    es_ejemplo: bool = False


def _membresia_gloma(db: Session, user: models.User) -> models.TeamMember:
    """La fila de `user` en el team DE GLOMA, no "su primer team".

    `get_membership_for_user` devuelve el primero que encuentre: alguien que
    esté en el team de Gloma y en otro resolvería la conexión —y el rol de
    owner— contra el team equivocado (auditoría 2026-12-21, hallazgo 2).
    """
    member = (
        db.query(models.TeamMember)
        .join(models.Team, models.Team.id == models.TeamMember.team_id)
        .join(models.User, models.User.id == models.Team.owner_user_id)
        .filter(
            models.TeamMember.user_id == user.id,
            func.lower(models.User.correo) == GLOMA_EMAIL,
        )
        .first()
    )
    if member is None:
        raise HTTPException(status_code=403, detail="No tienes acceso a este módulo")
    return member


def _team_id(db: Session, user: models.User) -> int:
    return _membresia_gloma(db, user).team_id


def _es_owner(db: Session, user: models.User) -> bool:
    return _membresia_gloma(db, user).role == "owner"


def _conexion(db: Session, team_id: int) -> Optional[models.MetaAdsConexion]:
    return db.query(models.MetaAdsConexion).filter_by(team_id=team_id).first()


def _metricas(imp: int, alc: int, cl: int, cle: int, gasto: Decimal, conv: int) -> dict:
    g = float(gasto or 0)
    return {
        "impresiones": imp, "alcance": alc, "clics": cl, "clics_enlace": cle,
        "gasto": round(g, 2), "conversaciones": conv,
        "ctr": round(100 * cl / imp, 2) if imp else None,
        "cpc": round(g / cl, 2) if cl else None,
        "cpm": round(1000 * g / imp, 2) if imp else None,
        "costo_por_conversacion": round(g / conv, 2) if conv else None,
    }


def _sumar(filas) -> dict:
    return _metricas(
        sum(f.impresiones for f in filas),
        # El alcance no se suma entre anuncios (la misma persona cuenta en
        # varios); la suma es un techo, y así se rotula en la pantalla.
        sum(f.alcance for f in filas),
        sum(f.clics for f in filas),
        sum(f.clics_enlace for f in filas),
        sum((f.gasto for f in filas), Decimal("0")),
        sum(f.conversaciones for f in filas),
    )


def _campanas(filas) -> List[CampanaOut]:
    por_campana: dict[str, list] = defaultdict(list)
    for f in filas:
        por_campana[f.campaign_id].append(f)
    campanas = []
    for cid, lista in por_campana.items():
        anuncios = [
            AnuncioOut(ad_id=f.ad_id, nombre=f.ad_name, conjunto=f.adset_name, **_sumar([f]))
            for f in sorted(lista, key=lambda x: x.gasto or 0, reverse=True)
        ]
        campanas.append(CampanaOut(
            campaign_id=cid, nombre=lista[0].campaign_name, anuncios=anuncios, **_sumar(lista),
        ))
    campanas.sort(key=lambda x: x.gasto, reverse=True)
    return campanas


@router.get("/access", response_model=AccesoOut)
def check_access(user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Responde 200 siempre: solo dice sí o no."""
    try:
        require_gloma_account(user=user, db=db)
    except HTTPException:
        return AccesoOut(allowed=False)
    return AccesoOut(allowed=True)


@router.get("/conexion", response_model=ConexionOut)
def ver_conexion(user: models.User = Depends(require_gloma_account), db: Session = Depends(get_db)):
    c = _conexion(db, _team_id(db, user))
    if c is None:
        return ConexionOut(conectada=False, puede_editar=_es_owner(db, user))
    return ConexionOut(
        conectada=True,
        ad_account_id=c.ad_account_id,
        nombre_cuenta=c.nombre_cuenta,
        moneda=c.moneda,
        activo=c.activo,
        ultima_sincronizacion_at=c.ultima_sincronizacion_at,
        ultimo_error=c.ultimo_error,
        puede_editar=_es_owner(db, user),
        permite_escritura=bool(c.permite_escritura),
    )


@router.put("/conexion", response_model=ConexionOut)
def guardar_conexion(
    body: ConexionIn,
    user: models.User = Depends(require_gloma_account),
    db: Session = Depends(get_db),
):
    if not _es_owner(db, user):
        raise HTTPException(status_code=403, detail="Solo el administrador de la cuenta puede conectarla")
    if not 20 <= len(body.access_token.strip()) <= 1024:
        raise HTTPException(status_code=422, detail="El token no tiene el formato esperado")
    _frenar(_team_id(db, user), "conexion", timedelta(minutes=1))
    try:
        meta_ads.normalizar_ad_account_id(body.ad_account_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="El id de la cuenta publicitaria no es válido")
    try:
        meta_ads.guardar_conexion(
            db, team_id=_team_id(db, user), ad_account_id=body.ad_account_id,
            token=body.access_token.strip(), user_id=user.id,
        )
    except meta_ads.MetaAdsError as exc:
        raise HTTPException(status_code=400, detail=exc.mensaje)
    return ver_conexion(user=user, db=db)


@router.post("/sincronizar")
def sincronizar(
    user: models.User = Depends(require_gloma_account),
    db: Session = Depends(get_db),
):
    if not _es_owner(db, user):
        raise HTTPException(status_code=403, detail="Solo el administrador de la cuenta puede sincronizar")
    c = _conexion(db, _team_id(db, user))
    if c is None or not c.activo:
        raise HTTPException(status_code=404, detail="No hay una cuenta publicitaria conectada")
    _frenar(c.team_id, "sincronizar")
    hoy = (datetime.utcnow() - timedelta(hours=5)).date()
    try:
        filas = meta_ads.sincronizar(db, c, hoy, dias=7)
    except meta_ads.MetaAdsError as exc:
        raise HTTPException(status_code=502, detail=exc.mensaje)
    return {"filas": filas}


@router.get("/reporte", response_model=ReporteOut)
def reporte(
    fecha: Optional[date] = Query(default=None),
    user: models.User = Depends(require_gloma_account),
    db: Session = Depends(get_db),
):
    c = _conexion(db, _team_id(db, user))
    vacio = ReporteOut(totales=MetricasOut(), campanas=[], tendencia=[], fechas_con_datos=[])
    if c is None:
        return vacio

    M = models.MetaAdsMetricaDiaria
    fechas = [
        f for (f,) in db.query(M.fecha).filter(M.conexion_id == c.id)
        .distinct().order_by(M.fecha.desc()).limit(90).all()
    ]
    if not fechas:
        vacio.moneda = c.moneda
        return vacio
    dia = fecha if fecha in fechas else fechas[0]

    filas = db.query(M).filter(M.conexion_id == c.id, M.fecha == dia).all()
    campanas = _campanas(filas)

    desde = dia - timedelta(days=13)
    tendencia = [
        DiaOut(fecha=f, gasto=round(float(g or 0), 2), impresiones=int(i or 0),
               clics=int(cl or 0), conversaciones=int(cv or 0))
        for f, g, i, cl, cv in db.query(
            M.fecha, func.sum(M.gasto), func.sum(M.impresiones),
            func.sum(M.clics), func.sum(M.conversaciones),
        )
        .filter(M.conexion_id == c.id, M.fecha >= desde, M.fecha <= dia)
        .group_by(M.fecha).order_by(M.fecha).all()
    ]

    ventana = db.query(M).filter(
        M.conexion_id == c.id, M.fecha >= dia - timedelta(days=6), M.fecha <= dia,
    ).all()
    recos = [RecomendacionOut(**{k: r[k] for k in ("ad_id", "anuncio", "campana", "accion", "motivo")})
             for r in meta_ads.recomendaciones(ventana)]

    return ReporteOut(
        recomendaciones=recos,
        es_ejemplo=any(f.campaign_id.startswith(meta_ads.PREFIJO_EJEMPLO) for f in filas),
        fecha=dia, moneda=c.moneda, totales=MetricasOut(**_sumar(filas)),
        campanas=campanas, tendencia=tendencia, fechas_con_datos=fechas,
    )


# ---------------------------------------------------------------------------
# Parciales de hoy
# ---------------------------------------------------------------------------

@router.get("/hoy", response_model=ReporteOut)
def parciales_de_hoy(
    user: models.User = Depends(require_gloma_account),
    db: Session = Depends(get_db),
):
    """Lo que va del día, pedido a Meta en el momento. No se guarda: el día no
    ha cerrado y el cron de las 2:00 a. m. lo trae completo mañana."""
    c = _conexion(db, _team_id(db, user))
    if c is None or not c.activo:
        raise HTTPException(status_code=404, detail="No hay una cuenta publicitaria conectada")
    _frenar(c.team_id, "hoy", timedelta(seconds=30))
    ahora_co = datetime.utcnow() - timedelta(hours=5)
    hoy = ahora_co.date()
    try:
        filas = meta_ads.filas_desde_insights(c, meta_ads.pedir_insights(c, hoy, hoy))
    except meta_ads.MetaAdsError as exc:
        raise HTTPException(status_code=502, detail=exc.mensaje)

    es_ejemplo = False
    M = models.MetaAdsMetricaDiaria
    if not filas and acciones.modo_ejemplo_permitido():
        # Local con datos de ejemplo: lo que va de hoy = ayer × fracción del día.
        ayer = db.query(M).filter(
            M.conexion_id == c.id, M.fecha == hoy - timedelta(days=1),
            M.campaign_id.like(meta_ads.PREFIJO_EJEMPLO + "%"),
        ).all()
        frac = max(0.05, (ahora_co.hour * 60 + ahora_co.minute) / 1440)
        filas = [M(
            conexion_id=c.id, fecha=hoy, campaign_id=f.campaign_id, campaign_name=f.campaign_name,
            adset_id=f.adset_id, adset_name=f.adset_name, ad_id=f.ad_id, ad_name=f.ad_name,
            impresiones=int(f.impresiones * frac), alcance=int(f.alcance * frac),
            clics=int(f.clics * frac), clics_enlace=int(f.clics_enlace * frac),
            gasto=(f.gasto * Decimal(str(round(frac, 4)))).quantize(Decimal("1")),
            conversaciones=int(f.conversaciones * frac), acciones=[],
        ) for f in ayer]
        es_ejemplo = bool(filas)

    return ReporteOut(
        fecha=hoy, moneda=c.moneda, totales=MetricasOut(**_sumar(filas)),
        campanas=_campanas(filas), tendencia=[], fechas_con_datos=[],
        parcial=True, es_ejemplo=es_ejemplo,
    )


# ---------------------------------------------------------------------------
# Estructura y acciones
# ---------------------------------------------------------------------------

class ObjetoOut(BaseModel):
    nivel: str
    objeto_id: str
    nombre: Optional[str] = None
    estado: Optional[str] = None
    estado_efectivo: Optional[str] = None
    presupuesto_diario: Optional[int] = None     # unidad de Meta
    presupuesto_total: Optional[int] = None
    es_ejemplo: bool = False
    hijos: List["ObjetoOut"] = []


ObjetoOut.model_rebuild()


class ObjetosOut(BaseModel):
    moneda: Optional[str] = None
    offset: Optional[int] = None                 # unidad de Meta → moneda: dividir por esto
    techo: Optional[int] = None                  # unidad de Meta; None = no se puede cambiar
    permite_escritura: bool = False
    puede_editar: bool = False
    campanas: List[ObjetoOut] = []


class EstadoIn(BaseModel):
    nivel: Literal["campaign", "adset", "ad"]
    objeto_id: str = Field(..., min_length=1, max_length=40)
    estado: Literal["ACTIVE", "PAUSED", "ARCHIVED"]


class PresupuestoIn(BaseModel):
    nivel: Literal["campaign", "adset"]
    objeto_id: str = Field(..., min_length=1, max_length=40)
    # Unidad de Meta, entero estricto: un float o un texto no se aceptan.
    presupuesto_actual: StrictInt = Field(..., gt=0)
    presupuesto_nuevo: StrictInt = Field(..., gt=0, le=10**12)


class AccionOut(BaseModel):
    id: int
    creado_at: datetime
    user_correo: Optional[str] = None
    nivel: str
    objeto_id: str
    objeto_nombre: Optional[str] = None
    accion: str
    antes: Optional[dict] = None
    solicitado: Optional[dict] = None
    despues: Optional[dict] = None
    resultado: str
    error: Optional[str] = None


def _accion_out(a: models.MetaAdsAccion) -> AccionOut:
    return AccionOut(
        id=a.id, creado_at=a.creado_at, user_correo=a.user_correo, nivel=a.nivel,
        objeto_id=a.objeto_id, objeto_nombre=a.objeto_nombre, accion=a.accion, antes=a.antes,
        solicitado=a.solicitado, despues=a.despues, resultado=a.resultado, error=a.error,
    )


def _objeto_out(o: models.MetaAdsObjeto, hijos=None) -> ObjetoOut:
    return ObjetoOut(
        nivel=o.nivel, objeto_id=o.objeto_id, nombre=o.nombre, estado=o.estado,
        estado_efectivo=o.estado_efectivo, presupuesto_diario=o.presupuesto_diario,
        presupuesto_total=o.presupuesto_total, es_ejemplo=bool(o.es_ejemplo), hijos=hijos or [],
    )


@router.get("/objetos", response_model=ObjetosOut)
def objetos(user: models.User = Depends(require_gloma_account), db: Session = Depends(get_db)):
    c = _conexion(db, _team_id(db, user))
    if c is None:
        return ObjetosOut()
    O = models.MetaAdsObjeto
    todos = db.query(O).filter(O.conexion_id == c.id).order_by(O.nombre).all()
    if not acciones.modo_ejemplo_permitido():
        todos = [o for o in todos if not o.es_ejemplo]
    por_padre: dict[Optional[str], list] = defaultdict(list)
    for o in todos:
        por_padre[o.padre_id].append(o)

    def armar(o):
        return _objeto_out(o, [armar(h) for h in por_padre.get(o.objeto_id, []) if h.nivel != o.nivel])

    try:
        off, techo = acciones.offset(c.moneda), acciones.techo_unidades_meta(c.moneda)
    except acciones.AccionError:
        off, techo = None, None
    return ObjetosOut(
        moneda=c.moneda, offset=off, techo=techo, permite_escritura=bool(c.permite_escritura),
        puede_editar=_es_owner(db, user),
        campanas=[armar(o) for o in todos if o.nivel == "campaign"],
    )


def _contexto(request: Request, user, db, llave: Optional[str]) -> acciones.Contexto:
    if not _es_owner(db, user):
        raise HTTPException(status_code=403, detail="Solo el administrador de la cuenta puede cambiar anuncios")
    return acciones.Contexto(
        user=user, team_id=_team_id(db, user), idempotency_key=(llave or "").strip(),
        # Detrás de API Gateway, `client.host` es el gateway. El primer valor
        # de X-Forwarded-For es informativo (el cliente puede falsearlo).
        ip=(request.headers.get("x-forwarded-for", "").split(",")[0].strip()
            or (request.client.host if request.client else None)),
        user_agent=request.headers.get("user-agent"),
    )


def _correr(fn):
    try:
        return _accion_out(fn())
    except acciones.AccionError as exc:
        detalle = {"mensaje": exc.mensaje, **exc.extra} if exc.extra else exc.mensaje
        raise HTTPException(status_code=exc.status, detail=detalle)
    except meta_ads.MetaAdsError as exc:
        raise HTTPException(status_code=502, detail=exc.mensaje)


@router.post("/acciones/estado", response_model=AccionOut)
def accion_estado(
    body: EstadoIn,
    request: Request,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    user: models.User = Depends(require_gloma_account),
    db: Session = Depends(get_db),
):
    ctx = _contexto(request, user, db, idempotency_key)
    c = _conexion(db, ctx.team_id)
    if c is None or not c.activo:
        raise HTTPException(status_code=404, detail="No hay una cuenta publicitaria conectada")
    return _correr(lambda: acciones.cambiar_estado(db, c, ctx, body.nivel, body.objeto_id, body.estado))


@router.post("/acciones/presupuesto", response_model=AccionOut)
def accion_presupuesto(
    body: PresupuestoIn,
    request: Request,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    user: models.User = Depends(require_gloma_account),
    db: Session = Depends(get_db),
):
    ctx = _contexto(request, user, db, idempotency_key)
    c = _conexion(db, ctx.team_id)
    if c is None or not c.activo:
        raise HTTPException(status_code=404, detail="No hay una cuenta publicitaria conectada")
    return _correr(lambda: acciones.cambiar_presupuesto(
        db, c, ctx, body.nivel, body.objeto_id, body.presupuesto_actual, body.presupuesto_nuevo,
    ))


@router.get("/acciones", response_model=List[AccionOut])
def historial(user: models.User = Depends(require_gloma_account), db: Session = Depends(get_db)):
    c = _conexion(db, _team_id(db, user))
    if c is None:
        return []
    A = models.MetaAdsAccion
    return [_accion_out(a) for a in
            db.query(A).filter(A.conexion_id == c.id).order_by(A.creado_at.desc(), A.id.desc()).limit(30).all()]
