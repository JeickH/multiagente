"""Acciones sobre los anuncios de Meta: activar, pausar, archivar y presupuesto.

Mueven dinero real del anunciante, así que cada una pasa por los controles de
la revisión de diseño de seguridad (2026-12-22). En orden:

  1. Idempotencia: el cliente manda `Idempotency-Key` (un UUID por modal). Si
     ya hay una acción con esa llave en la conexión, se devuelve esa y no se
     llama a Meta otra vez (doble clic, reintento del navegador).
  2. Freno por team contado desde la base (sobrevive a reinicios de Fargate
     Spot), no en memoria.
  3. Bloqueo por objeto (`pg_advisory_lock`) durante leer → validar → escribir:
     dos acciones sobre el mismo anuncio no se pisan.
  4. Ejemplo o real. Los objetos sembrados por `scripts/ejemplo_meta_ads.py`
     (`es_ejemplo`) se simulan y JAMÁS llaman a Meta; además solo se permiten
     si `APP_ENV` es explícitamente `local` o `development`. Lo real exige
     ids numéricos y una conexión con `ads_management` (`permite_escritura`).
  5. Lectura en vivo del objeto en Meta: tiene que ser de ESTA cuenta
     publicitaria (el token puede ver otras) y del nivel pedido.
  6. Reglas de negocio: no reactivar lo archivado; presupuesto solo diario y
     solo donde ya existe; techo por moneda (falla cerrada si la moneda no
     tiene techo); ±50 % por acción; tope acumulado de 2× en 24 h; 15 min
     entre subidas.
  7. Bitácora: fila `pendiente` con commit propio ANTES de llamar a Meta, que
     se cierra una sola vez con lo que Meta devuelve al releer.
  8. Aviso por correo de cada subida de presupuesto y cada activación, si
     `META_ADS_AVISO_A` está configurado. Nunca tumba la acción.

Unidades: todo el dinero viaja en la unidad mínima de Meta (entero). Con
offset 1 (COP, CLP…) eso son pesos; con offset 100 (USD…) son centavos. La
conversión a pesos/dólares es solo para mostrar.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import models
from . import meta_ads
from .crypto import decrypt_secret

logger = logging.getLogger(__name__)

# Doc de Meta «Currency Codes and Offsets» (verificada el 2026-12-22).
OFFSET_1 = {"CLP", "COP", "CRC", "HUF", "ISK", "IDR", "JPY", "KRW", "PYG", "TWD", "VND"}
OFFSET_100 = {
    "DZD", "ARS", "AUD", "BHD", "BDT", "BOB", "BGN", "BRL", "GBP", "CAD", "CNY", "CZK",
    "DKK", "EGP", "EUR", "GTQ", "HNL", "HKD", "INR", "ILS", "JOD", "KES", "MOP", "MYR",
    "MXN", "NZD", "NIO", "NGN", "NOK", "PKR", "PEN", "PHP", "PLN", "QAR", "RON", "RUB",
    "SAR", "RSD", "SGD", "ZAR", "SEK", "CHF", "THB", "TRY", "AED", "UAH", "USD", "UYU",
}
# Techo diario por defecto, en unidades de la moneda (pesos, no centavos).
# Solo COP trae default; cualquier otra moneda necesita su variable de entorno
# `META_ADS_PRESUPUESTO_MAX_<MONEDA>` o la acción se rechaza.
TECHO_DEFAULT = {"COP": 2_000_000}

MAX_ACCIONES_HORA = 30
CAMBIO_MAX_POR_ACCION = 0.5          # ±50 %
TOPE_ACUMULADO_24H = 2.0             # nunca más del doble de lo que tenía hace 24 h
ESPERA_ENTRE_SUBIDAS = timedelta(minutes=15)
TIMEOUT_ESCRITURA = 20.0

ESTADOS = {"ACTIVE": "activar", "PAUSED": "pausar", "ARCHIVED": "archivar"}
NIVELES = ("campaign", "adset", "ad")
_ID_REAL = re.compile(r"^\d{1,32}$")


class AccionError(Exception):
    def __init__(self, status: int, mensaje: str, extra: Optional[dict] = None):
        super().__init__(mensaje)
        self.status = status
        self.mensaje = mensaje
        self.extra = extra or {}


@dataclass
class Contexto:
    user: models.User
    team_id: int
    idempotency_key: str
    ip: Optional[str] = None
    user_agent: Optional[str] = None


# ---------------------------------------------------------------------------
# Monedas y entorno
# ---------------------------------------------------------------------------

def offset(moneda: Optional[str]) -> int:
    m = (moneda or "").upper()
    if m in OFFSET_1:
        return 1
    if m in OFFSET_100:
        return 100
    raise AccionError(409, "La moneda de la cuenta no está soportada para cambiar presupuestos")


def techo_unidades_meta(moneda: Optional[str]) -> int:
    """Techo diario en la unidad de Meta. Falla cerrada si no hay techo."""
    m = (moneda or "").upper()
    crudo = os.getenv(f"META_ADS_PRESUPUESTO_MAX_{m}", "").strip()
    try:
        techo = int(crudo) if crudo else TECHO_DEFAULT.get(m)
    except ValueError:
        techo = None
    if not techo or techo <= 0:
        raise AccionError(409, "No hay un techo de presupuesto configurado para esta moneda")
    return techo * offset(m)


def modo_ejemplo_permitido() -> bool:
    # Explícito: si APP_ENV falta o trae otra cosa, se trata como producción.
    return (os.getenv("APP_ENV") or "").strip().lower() in ("local", "development")


# ---------------------------------------------------------------------------
# Meta en vivo
# ---------------------------------------------------------------------------

_CAMPOS = {
    "campaign": "id,name,account_id,objective,status,effective_status,daily_budget,lifetime_budget",
    "adset": "id,name,account_id,campaign_id,status,effective_status,daily_budget,lifetime_budget",
    "ad": "id,name,account_id,adset_id,status,effective_status",
}


def _entero_o_none(v) -> Optional[int]:
    try:
        return int(v) if v not in (None, "", "0") else None
    except (TypeError, ValueError):
        return None


def leer_en_vivo(conexion: models.MetaAdsConexion, nivel: str, objeto_id: str, token: str) -> dict:
    datos = meta_ads._get(objeto_id, token, conexion.api_version, {"fields": _CAMPOS[nivel]})
    cuenta = str(datos.get("account_id") or "").removeprefix("act_")
    if cuenta != str(conexion.ad_account_id).removeprefix("act_"):
        logger.warning("meta ads acción: objeto %s no es de la cuenta %s", objeto_id, conexion.ad_account_id)
        raise AccionError(404, "Ese objeto no pertenece a la cuenta publicitaria conectada")
    # El nivel se confirma por los campos que solo trae cada tipo.
    if (nivel == "adset" and not datos.get("campaign_id")) or (nivel == "ad" and not datos.get("adset_id")) \
            or (nivel == "campaign" and not datos.get("objective")):
        raise AccionError(409, "El objeto no es del nivel indicado")
    return {
        "nombre": datos.get("name"),
        "estado": datos.get("status"),
        "estado_efectivo": datos.get("effective_status"),
        "presupuesto_diario": _entero_o_none(datos.get("daily_budget")),
        "presupuesto_total": _entero_o_none(datos.get("lifetime_budget")),
    }


def _escribir(conexion: models.MetaAdsConexion, objeto_id: str, token: str, datos: dict) -> None:
    """POST a Meta. Lanza `TimeoutError` si no se sabe si se aplicó."""
    url = f"{meta_ads.GRAPH}/{conexion.api_version}/{objeto_id}"
    try:
        r = httpx.post(url, data=datos, timeout=TIMEOUT_ESCRITURA,
                       headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError:
        # Timeout, red, protocolo…: no se sabe si Meta lo aplicó.
        raise TimeoutError() from None
    if r.status_code >= 400:
        try:
            err = (r.json() or {}).get("error") or {}
        except ValueError:
            err = {}
        logger.warning("meta ads acción: HTTP %s code=%s subcode=%s fbtrace=%s objeto=%s",
                       r.status_code, err.get("code"), err.get("error_subcode"),
                       err.get("fbtrace_id"), objeto_id)
        raise AccionError(502, _mensaje_escritura(err))


def _mensaje_escritura(err: dict) -> str:
    codigo = err.get("code")
    if codigo == 190:
        return "El token venció; genera uno nuevo"
    if codigo in (10, 200) or (isinstance(codigo, int) and 200 <= codigo < 300):
        return "El token no tiene permiso ads_management sobre esa cuenta"
    if codigo == 100:
        return "Meta no aceptó el cambio (revisa que el valor esté dentro de lo que permite Meta)"
    if codigo in (17, 613, 80004):
        return "Meta está limitando las llamadas; intenta en unos minutos"
    return "Meta no aceptó el cambio"


# ---------------------------------------------------------------------------
# Bloqueo, freno y bitácora
# ---------------------------------------------------------------------------

def _llave_lock(conexion_id: int, objeto_id: str) -> int:
    h = hashlib.sha256(f"meta-ads:{conexion_id}:{objeto_id}".encode()).digest()
    return int.from_bytes(h[:8], "big", signed=True)


class _Bloqueo:
    """Bloqueo por objeto con `pg_try_advisory_lock` en una conexión PROPIA.

    No se usa la de la `Session`: cada `commit()` la devuelve al pool, y el
    unlock terminaba corriendo en otra conexión (devolvía false y el lock
    quedaba pegado a una conexión del pool; auditoría 2026-12-22, N1). Aquí la
    conexión se abre al entrar y se cierra al salir, con el unlock en la misma.
    «try» y no espera: si otro cambio sobre el mismo objeto está en curso, se
    responde 409 en vez de ocupar un hilo esperando.
    """

    def __init__(self, db: Session, llave: int):
        self.llave = llave
        bind = db.get_bind()
        self.engine = bind if bind is not None and bind.dialect.name == "postgresql" else None
        self.conn = None

    def __enter__(self):
        if self.engine is None:
            return self
        self.conn = self.engine.connect()
        tomado = self.conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": self.llave}).scalar()
        if not tomado:
            self.conn.close()
            self.conn = None
            raise AccionError(409, "Hay otro cambio en curso sobre este objeto; intenta en un momento")
        return self

    def __exit__(self, *exc):
        if self.conn is not None:
            try:
                self.conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": self.llave})
            finally:
                self.conn.close()


def _frenar(db: Session, conexion_id: int) -> None:
    hace_una_hora = datetime.utcnow() - timedelta(hours=1)
    n = (
        db.query(models.MetaAdsAccion)
        .filter(models.MetaAdsAccion.conexion_id == conexion_id,
                models.MetaAdsAccion.creado_at >= hace_una_hora)
        .count()
    )
    if n >= MAX_ACCIONES_HORA:
        raise AccionError(429, "Demasiados cambios en la última hora; espera un poco")


def _abrir(db, conexion, ctx, objeto, accion, antes, solicitado) -> models.MetaAdsAccion:
    fila = models.MetaAdsAccion(
        conexion_id=conexion.id, team_id=ctx.team_id, ad_account_id=conexion.ad_account_id,
        user_id=ctx.user.id, user_correo=(ctx.user.correo or "")[:255],
        nivel=objeto.nivel, objeto_id=objeto.objeto_id, objeto_nombre=(objeto.nombre or "")[:255],
        accion=accion, antes=antes, solicitado=solicitado, resultado="pendiente",
        idempotency_key=ctx.idempotency_key, ip=(ctx.ip or "")[:64] or None,
        user_agent=(ctx.user_agent or "")[:255] or None,
    )
    db.add(fila)
    db.commit()  # queda constancia del intento antes de tocar Meta
    return fila


def _cerrar(db, fila, resultado, despues=None, error=None) -> None:
    fila.resultado = resultado
    fila.despues = despues
    fila.error = error
    fila.cerrado_at = datetime.utcnow()
    db.commit()


def _actualizar_cache(objeto: models.MetaAdsObjeto, vivo: dict) -> None:
    for k in ("nombre", "estado", "estado_efectivo", "presupuesto_diario", "presupuesto_total"):
        if k in vivo:
            setattr(objeto, k, vivo[k])
    objeto.actualizado_at = datetime.utcnow()


def _aviso(conexion, ctx, objeto, accion, antes, despues) -> None:
    destino = (os.getenv("META_ADS_AVISO_A") or "").strip()
    texto = (f"{ctx.user.correo} hizo «{accion}» en {objeto.nivel} «{objeto.nombre}» "
             f"(act_{conexion.ad_account_id}). Antes: {antes}. Después: {despues}.")
    if not destino:
        logger.info("meta ads acción con dinero (sin META_ADS_AVISO_A, no se envía correo): %s", accion)
        return

    def enviar():
        try:
            from .correo_promo import _cliente_ses
            _cliente_ses().send_email(
                FromEmailAddress=os.getenv("DEMO_CORREO_REMITENTE") or "Gloma <contacto@glomacx.com>",
                Destination={"ToAddresses": [destino]},
                Content={"Simple": {
                    "Subject": {"Data": f"Gloma · cambio en anuncios: {accion}", "Charset": "UTF-8"},
                    "Body": {"Text": {"Data": texto, "Charset": "UTF-8"}},
                }},
            )
        except Exception as exc:  # noqa: BLE001 — el aviso nunca tumba la acción
            logger.warning("meta ads: no se pudo enviar el aviso (%s)", type(exc).__name__)

    threading.Thread(target=enviar, daemon=True).start()


# ---------------------------------------------------------------------------
# Acciones
# ---------------------------------------------------------------------------

def _objeto(db, conexion, nivel, objeto_id) -> models.MetaAdsObjeto:
    if nivel not in NIVELES:
        raise AccionError(422, "Nivel inválido")
    o = (
        db.query(models.MetaAdsObjeto)
        .filter_by(conexion_id=conexion.id, nivel=nivel, objeto_id=objeto_id)
        .first()
    )
    if o is None:
        raise AccionError(404, "No encontramos ese objeto; actualiza la lista")
    return o


def _ya_hecha(db, conexion, ctx, nivel: str, objeto_id: str, accion: str,
              solicitado: dict) -> Optional[models.MetaAdsAccion]:
    """La acción que ya se registró con esta llave, si la hay.

    Una llave es de UN pedido: si llega con otro objeto u otro cambio, es un
    error del cliente (422). Si el pedido original falló, se repite el error
    (409) en vez de devolver 200 y que la pantalla diga «Listo».
    """
    previa = (
        db.query(models.MetaAdsAccion)
        .filter_by(conexion_id=conexion.id, idempotency_key=ctx.idempotency_key)
        .first()
    )
    if previa is None:
        return None
    if (previa.nivel, previa.objeto_id, previa.accion, previa.solicitado) != (nivel, objeto_id, accion, solicitado):
        raise AccionError(422, "Esa llave ya se usó para otro cambio; recarga e intenta de nuevo")
    if previa.resultado == "error":
        raise AccionError(409, previa.error or "Ese cambio falló; recarga e intenta de nuevo")
    if previa.resultado == "pendiente":
        # La task se cayó a mitad: no sabemos si Meta lo aplicó.
        raise AccionError(409, "No sabemos si ese cambio se aplicó; recarga y revisa el estado")
    return previa


def _preparar(db, conexion, ctx, nivel, objeto_id):
    """Comunes a las dos acciones. Devuelve (objeto, token | None)."""
    if not ctx.idempotency_key or len(ctx.idempotency_key) > 64:
        raise AccionError(422, "Falta la llave de idempotencia")
    objeto = _objeto(db, conexion, nivel, objeto_id)
    if objeto.es_ejemplo:
        if not modo_ejemplo_permitido():
            raise AccionError(403, "Las acciones de ejemplo solo existen en el entorno local")
        return objeto, None
    if not _ID_REAL.match(objeto_id):
        raise AccionError(422, "Id de objeto inválido")
    if not conexion.permite_escritura:
        raise AccionError(403, "El token conectado solo puede leer: conecta uno con ads_management")
    return objeto, decrypt_secret(conexion.encrypted_access_token)


def _estado_simulado(objeto) -> dict:
    return {"nombre": objeto.nombre, "estado": objeto.estado, "estado_efectivo": objeto.estado_efectivo,
            "presupuesto_diario": objeto.presupuesto_diario, "presupuesto_total": objeto.presupuesto_total}


def _ejecutar(db, conexion, ctx, objeto, token, accion, antes, solicitado, cambio: dict,
              simular: callable) -> models.MetaAdsAccion:
    fila = _abrir(db, conexion, ctx, objeto, accion, antes, solicitado)
    if token is None:  # ejemplo: nunca se construye un cliente HTTP
        simular()
        despues = _estado_simulado(objeto)
        _cerrar(db, fila, "simulado", despues)
        return fila
    try:
        _escribir(conexion, objeto.objeto_id, token, cambio)
    except TimeoutError:
        try:
            vivo = leer_en_vivo(conexion, objeto.nivel, objeto.objeto_id, token)
            _actualizar_cache(objeto, vivo)
            _cerrar(db, fila, "desconocido", vivo, "Meta no respondió a tiempo; revisa el estado actual")
        except Exception:  # noqa: BLE001
            _cerrar(db, fila, "desconocido", None, "Meta no respondió a tiempo; revisa el estado actual")
        return fila
    except AccionError as exc:
        _cerrar(db, fila, "error", None, exc.mensaje[:255])
        raise
    try:
        vivo = leer_en_vivo(conexion, objeto.nivel, objeto.objeto_id, token)
    except Exception:  # noqa: BLE001 — Meta aceptó; la relectura no debe dejarla pendiente
        logger.warning("meta ads acción %s: aplicada pero no se pudo releer", fila.id)
        _cerrar(db, fila, "ok", None)
        return fila
    _actualizar_cache(objeto, vivo)
    _cerrar(db, fila, "ok", vivo)
    return fila


def cambiar_estado(db: Session, conexion: models.MetaAdsConexion, ctx: Contexto,
                   nivel: str, objeto_id: str, estado: str) -> models.MetaAdsAccion:
    if estado not in ESTADOS:
        raise AccionError(422, "Estado inválido")
    firma = (nivel, objeto_id, ESTADOS[estado], {"estado": estado})
    previa = _ya_hecha(db, conexion, ctx, *firma)
    if previa is not None:
        return previa
    _frenar(db, conexion.id)
    with _Bloqueo(db, _llave_lock(conexion.id, objeto_id)):
        previa = _ya_hecha(db, conexion, ctx, *firma)
        if previa is not None:
            return previa
        objeto, token = _preparar(db, conexion, ctx, nivel, objeto_id)
        antes = _estado_simulado(objeto) if token is None else leer_en_vivo(conexion, nivel, objeto_id, token)
        if antes.get("estado") in ("ARCHIVED", "DELETED"):
            raise AccionError(409, "Ese objeto está archivado y no se puede volver a cambiar")
        if antes.get("estado") == estado:
            raise AccionError(409, "Ya está en ese estado")
        if estado == "ACTIVE":
            _revisar_techo_al_activar(db, conexion, objeto, antes, token)

        def simular():
            objeto.estado = estado
            objeto.estado_efectivo = estado
            # Archivar una campaña o un conjunto arrastra a sus hijos, como en Meta.
            if estado == "ARCHIVED" and nivel != "ad":
                for hijo in _descendientes(db, conexion.id, objeto):
                    hijo.estado = hijo.estado_efectivo = "ARCHIVED"

        fila = _ejecutar(db, conexion, ctx, objeto, token, ESTADOS[estado], antes,
                         {"estado": estado}, {"status": estado}, simular)
        if estado == "ACTIVE" and fila.resultado in ("ok", "simulado"):
            _aviso(conexion, ctx, objeto, "activar", antes, fila.despues)
        return fila


def _revisar_techo_al_activar(db, conexion, objeto, vivo: dict, token: Optional[str]) -> None:
    """Activar es cuando empieza el gasto: si el presupuesto del objeto, de sus
    padres (conjunto, campaña) o de sus conjuntos hijos activos pasa del techo,
    primero hay que bajarlo. Los padres se leen en vivo cuando hay token (la
    caché puede estar vieja); los hijos, de la caché recién refrescada."""
    techo = techo_unidades_meta(conexion.moneda)
    presupuestos = [vivo.get("presupuesto_diario")]
    O = models.MetaAdsObjeto
    padre_id = objeto.padre_id
    for _ in range(2):
        if not padre_id:
            break
        padre = db.query(O).filter(O.conexion_id == conexion.id, O.objeto_id == padre_id).first()
        if padre is None:
            break
        if token is not None:
            presupuestos.append(leer_en_vivo(conexion, padre.nivel, padre.objeto_id, token).get("presupuesto_diario"))
        else:
            presupuestos.append(padre.presupuesto_diario)
        padre_id = padre.padre_id
    if objeto.nivel != "ad":
        presupuestos += [h.presupuesto_diario for h in _descendientes(db, conexion.id, objeto)
                         if h.nivel == "adset" and h.estado == "ACTIVE"]
    if any(p and p > techo for p in presupuestos):
        raise AccionError(409, "El presupuesto supera el techo diario configurado; bájalo antes de activar")


def _descendientes(db, conexion_id: int, objeto: models.MetaAdsObjeto) -> list:
    O = models.MetaAdsObjeto
    hijos = db.query(O).filter(O.conexion_id == conexion_id, O.padre_id == objeto.objeto_id).all()
    todos = list(hijos)
    for h in hijos:
        todos += db.query(O).filter(O.conexion_id == conexion_id, O.padre_id == h.objeto_id).all()
    return todos


def _base_24h(db, conexion_id: int, objeto_id: str, actual: int) -> int:
    """Presupuesto que tenía el objeto antes de su primer cambio en 24 h."""
    A = models.MetaAdsAccion
    primera = (
        db.query(A)
        .filter(A.conexion_id == conexion_id, A.objeto_id == objeto_id, A.accion == "presupuesto",
                A.resultado.in_(("ok", "simulado", "desconocido", "pendiente")),
                A.creado_at >= datetime.utcnow() - timedelta(hours=24))
        .order_by(A.creado_at.asc())
        .first()
    )
    base = (primera.antes or {}).get("presupuesto_diario") if primera else None
    return int(base) if base else actual


def _ultima_subida(db, conexion_id: int, objeto_id: str) -> Optional[datetime]:
    A = models.MetaAdsAccion
    filas = (
        db.query(A)
        .filter(A.conexion_id == conexion_id, A.objeto_id == objeto_id, A.accion == "presupuesto",
                A.resultado.in_(("ok", "simulado", "desconocido", "pendiente")))
        .order_by(A.creado_at.desc()).limit(10).all()
    )
    for f in filas:
        antes = (f.antes or {}).get("presupuesto_diario") or 0
        pedido = (f.solicitado or {}).get("presupuesto_diario") or 0
        if pedido > antes:
            return f.creado_at
    return None


def validar_presupuesto(db, conexion, objeto_id: str, actual: Optional[int], nuevo: int,
                        lifetime: Optional[int]) -> None:
    if lifetime:
        raise AccionError(409, "Este objeto usa presupuesto total, no diario; cámbialo en Meta")
    if not actual:
        raise AccionError(409, "El presupuesto de esto se maneja en otro nivel (campaña o conjunto)")
    if nuevo <= 0:
        raise AccionError(422, "El presupuesto tiene que ser mayor que cero")
    techo = techo_unidades_meta(conexion.moneda)
    if nuevo > techo:
        raise AccionError(422, "Pasa del techo diario configurado para esta cuenta", {"techo": techo})
    if nuevo > actual * (1 + CAMBIO_MAX_POR_ACCION) or nuevo < actual * (1 - CAMBIO_MAX_POR_ACCION):
        raise AccionError(422, "En un solo cambio se puede subir o bajar como máximo 50 %")
    if nuevo > actual:
        base = _base_24h(db, conexion.id, objeto_id, actual)
        if nuevo > base * TOPE_ACUMULADO_24H:
            raise AccionError(422, "En 24 horas no se puede pasar del doble del presupuesto que tenía",
                              {"maximo": int(base * TOPE_ACUMULADO_24H)})
        ultima = _ultima_subida(db, conexion.id, objeto_id)
        if ultima and datetime.utcnow() - ultima < ESPERA_ENTRE_SUBIDAS:
            raise AccionError(429, "Espera 15 minutos entre subidas de presupuesto del mismo objeto")


def cambiar_presupuesto(db: Session, conexion: models.MetaAdsConexion, ctx: Contexto,
                        nivel: str, objeto_id: str, presupuesto_actual: int,
                        presupuesto_nuevo: int) -> models.MetaAdsAccion:
    if nivel not in ("campaign", "adset"):
        raise AccionError(422, "El presupuesto se cambia en la campaña o en el conjunto")
    offset(conexion.moneda)  # moneda soportada, o 409
    firma = (nivel, objeto_id, "presupuesto", {"presupuesto_diario": presupuesto_nuevo})
    previa = _ya_hecha(db, conexion, ctx, *firma)
    if previa is not None:
        return previa
    _frenar(db, conexion.id)
    with _Bloqueo(db, _llave_lock(conexion.id, objeto_id)):
        previa = _ya_hecha(db, conexion, ctx, *firma)
        if previa is not None:
            return previa
        objeto, token = _preparar(db, conexion, ctx, nivel, objeto_id)
        antes = _estado_simulado(objeto) if token is None else leer_en_vivo(conexion, nivel, objeto_id, token)
        actual = antes.get("presupuesto_diario")
        if actual and actual != presupuesto_actual:
            raise AccionError(409, "El presupuesto cambió mientras tanto; recarga",
                              {"presupuesto_actual": actual})
        validar_presupuesto(db, conexion, objeto_id, actual, presupuesto_nuevo, antes.get("presupuesto_total"))

        def simular():
            objeto.presupuesto_diario = presupuesto_nuevo

        fila = _ejecutar(db, conexion, ctx, objeto, token, "presupuesto", antes,
                         {"presupuesto_diario": presupuesto_nuevo},
                         {"daily_budget": str(presupuesto_nuevo)}, simular)
        if presupuesto_nuevo > actual and fila.resultado in ("ok", "simulado"):
            _aviso(conexion, ctx, objeto, "subir presupuesto", actual, presupuesto_nuevo)
        return fila
