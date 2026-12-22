"""Métricas de los anuncios de Meta (Marketing API, `/act_<id>/insights`).

Hoy solo la usa la cuenta de Gloma (el router la protege con
`require_gloma_account`). La conexión guarda el id de la cuenta publicitaria y
un token con permiso `ads_read`, cifrado con Fernet (regla de seguridad #3).

El cron (`POST /internal/meta-ads/tick`, una vez al día) pide las métricas por
anuncio de los últimos `DIAS_A_REPASAR` días y las reescribe: Meta sigue
ajustando la atribución un par de días después, así que el número de ayer que
se guardó hoy no es el definitivo.

Seguridad:
  * El token viaja en la cabecera `Authorization`, nunca en la URL: así no
    queda en logs de proxies ni en el `paging.next` que devuelve Meta. La
    paginación se hace con el cursor `after`, no siguiendo `next`.
  * Ni el token ni la respuesta cruda de Meta salen al cliente; el detalle va a
    `logger` ya saneado y la pantalla recibe un mensaje genérico (regla #6).
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Iterable, Optional

import httpx
from sqlalchemy.orm import Session

from .. import models
from .crypto import decrypt_secret, encrypt_secret

logger = logging.getLogger(__name__)

GRAPH = "https://graph.facebook.com"
TIMEOUT = 30.0
DIAS_A_REPASAR = 3
MAX_PAGINAS = 20

CAMPOS = ",".join([
    "campaign_id", "campaign_name", "adset_id", "adset_name", "ad_id", "ad_name",
    "impressions", "reach", "clicks", "inline_link_clicks", "spend", "actions",
])

# Conversaciones iniciadas desde un anuncio Click-to-WhatsApp/Messenger.
ACCION_CONVERSACION = "onsite_conversion.messaging_conversation_started_7d"

_TOKEN_RE = re.compile(r"EAA[A-Za-z0-9_\-]{10,}")
_AD_ACCOUNT_RE = re.compile(r"^(act_)?(\d{5,20})$")


class MetaAdsError(Exception):
    """Error al hablar con Meta. `mensaje` es apto para mostrarse al cliente."""

    def __init__(self, mensaje: str):
        super().__init__(mensaje)
        self.mensaje = mensaje


def normalizar_ad_account_id(valor: str) -> str:
    """`act_123` o `123` → `123`. ValueError si no es un id de cuenta."""
    m = _AD_ACCOUNT_RE.match((valor or "").strip())
    if not m:
        raise ValueError("id de cuenta publicitaria inválido")
    return m.group(2)


def _sanear(texto: str) -> str:
    return _TOKEN_RE.sub("EAA<REDACTED>", texto or "")[:500]


def _mensaje_rechazo(r: httpx.Response) -> str:
    """Traduce el rechazo de Meta a algo accionable, sin copiar su texto.

    El 21-dic el CEO probó dos tokens y la pantalla solo decía «rechazó las
    credenciales o el id». La causa real era distinta en cada uno: a uno le
    faltaba el permiso `ads_read` y el otro venía con el id de una página, no
    de una cuenta publicitaria. Con el código de Meta se distingue cuál es.
    """
    try:
        error = (r.json() or {}).get("error") or {}
    except ValueError:
        error = {}
    codigo = error.get("code")
    if codigo == 190:
        return "El token venció o no es válido; genera uno nuevo"
    if codigo in (200, 10) or (isinstance(codigo, int) and 200 <= codigo < 300):
        return ("El token no tiene permiso ads_read sobre esa cuenta publicitaria: "
                "asígnale la cuenta al usuario del sistema y genera el token con ads_read")
    if codigo == 100:
        return "Ese id no es una cuenta publicitaria a la que el token tenga acceso"
    return "Meta rechazó las credenciales o el id de la cuenta"


def _get(path: str, token: str, version: str, params: dict) -> dict:
    url = f"{GRAPH}/{version}/{path}"
    try:
        r = httpx.get(
            url, params=params, timeout=TIMEOUT,
            headers={"Authorization": f"Bearer {token}"},
        )
    except httpx.HTTPError as exc:
        logger.warning("meta ads: sin respuesta de Meta (%s)", type(exc).__name__)
        raise MetaAdsError("Error temporal al conectar con Meta") from None
    if r.status_code >= 400:
        logger.warning("meta ads: HTTP %s %s", r.status_code, _sanear(r.text))
        if r.status_code in (400, 401, 403):
            raise MetaAdsError(_mensaje_rechazo(r))
        raise MetaAdsError("Error temporal al conectar con Meta")
    try:
        return r.json()
    except ValueError:
        raise MetaAdsError("Respuesta inesperada de Meta") from None


@dataclass
class InfoCuenta:
    nombre: Optional[str]
    moneda: Optional[str]


def validar_cuenta(ad_account_id: str, token: str, version: str = "v22.0") -> InfoCuenta:
    datos = _get(f"act_{ad_account_id}", token, version, {"fields": "name,currency,account_status"})
    return InfoCuenta(nombre=datos.get("name"), moneda=datos.get("currency"))


def tiene_permiso_escritura(token: str, version: str = "v22.0") -> bool:
    """¿El token trae `ads_management`? Sin él la conexión solo lee."""
    try:
        datos = _get("me/permissions", token, version, {})
    except MetaAdsError:
        return False
    return any(
        p.get("permission") == "ads_management" and p.get("status") == "granted"
        for p in datos.get("data") or []
    )


def guardar_conexion(
    db: Session, *, team_id: int, ad_account_id: str, token: str, user_id: int,
) -> models.MetaAdsConexion:
    """Valida contra Meta y guarda (o reemplaza) la conexión del team."""
    ad_id = normalizar_ad_account_id(ad_account_id)
    info = validar_cuenta(ad_id, token)
    escribe = tiene_permiso_escritura(token)
    conexion = db.query(models.MetaAdsConexion).filter_by(team_id=team_id).first()
    if conexion is None:
        conexion = models.MetaAdsConexion(team_id=team_id)
        db.add(conexion)
    elif conexion.ad_account_id != ad_id:
        # Otra cuenta publicitaria: la caché de objetos de la anterior ya no
        # vale (si quedara, validaría acciones sobre objetos ajenos).
        db.query(models.MetaAdsObjeto).filter_by(conexion_id=conexion.id).delete(synchronize_session=False)
    conexion.permite_escritura = escribe
    conexion.ad_account_id = ad_id
    conexion.encrypted_access_token = encrypt_secret(token)
    conexion.nombre_cuenta = (info.nombre or "")[:255] or None
    conexion.moneda = (info.moneda or "")[:8] or None
    conexion.activo = True
    conexion.ultimo_error = None
    conexion.registrada_por_user_id = user_id
    db.commit()
    db.refresh(conexion)
    return conexion


def _entero(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _decimal(v) -> Decimal:
    try:
        return Decimal(str(v)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0.00")


def _conversaciones(acciones: Iterable[dict]) -> int:
    for a in acciones or []:
        if a.get("action_type") == ACCION_CONVERSACION:
            return _entero(float(a.get("value") or 0))
    return 0


def pedir_insights(conexion: models.MetaAdsConexion, desde: date, hasta: date) -> list[dict]:
    """Una fila por anuncio y día entre `desde` y `hasta` (inclusive)."""
    token = decrypt_secret(conexion.encrypted_access_token)
    params = {
        "level": "ad",
        "fields": CAMPOS,
        "time_increment": "1",
        "time_range": json.dumps({"since": desde.isoformat(), "until": hasta.isoformat()}),
        "limit": "500",
    }
    filas: list[dict] = []
    for _ in range(MAX_PAGINAS):
        datos = _get(f"act_{conexion.ad_account_id}/insights", token, conexion.api_version, params)
        filas.extend(datos.get("data") or [])
        after = ((datos.get("paging") or {}).get("cursors") or {}).get("after")
        if not after or not (datos.get("paging") or {}).get("next"):
            break
        params = {**params, "after": after}
    return filas


def guardar_insights(db: Session, conexion: models.MetaAdsConexion, filas: list[dict]) -> int:
    """Upsert por (conexión, fecha, anuncio). Devuelve cuántas filas escribió."""
    escritas = 0
    for f in filas:
        ad_id = str(f.get("ad_id") or "")
        fecha_txt = f.get("date_start")
        if not ad_id or not fecha_txt:
            continue
        fecha = date.fromisoformat(fecha_txt)
        fila = (
            db.query(models.MetaAdsMetricaDiaria)
            .filter_by(conexion_id=conexion.id, fecha=fecha, ad_id=ad_id)
            .first()
        )
        if fila is None:
            fila = models.MetaAdsMetricaDiaria(conexion_id=conexion.id, fecha=fecha, ad_id=ad_id)
            db.add(fila)
        acciones = f.get("actions") or []
        fila.campaign_id = str(f.get("campaign_id") or "")
        fila.campaign_name = (f.get("campaign_name") or "")[:255] or None
        fila.adset_id = str(f.get("adset_id") or "") or None
        fila.adset_name = (f.get("adset_name") or "")[:255] or None
        fila.ad_name = (f.get("ad_name") or "")[:255] or None
        fila.impresiones = _entero(f.get("impressions"))
        fila.alcance = _entero(f.get("reach"))
        fila.clics = _entero(f.get("clicks"))
        fila.clics_enlace = _entero(f.get("inline_link_clicks"))
        fila.gasto = _decimal(f.get("spend"))
        fila.conversaciones = _conversaciones(acciones)
        fila.acciones = acciones
        fila.actualizado_at = datetime.utcnow()
        escritas += 1
    return escritas


def _paginado(path: str, token: str, version: str, params: dict) -> list[dict]:
    salida: list[dict] = []
    for _ in range(MAX_PAGINAS):
        datos = _get(path, token, version, params)
        salida.extend(datos.get("data") or [])
        after = ((datos.get("paging") or {}).get("cursors") or {}).get("after")
        if not after or not (datos.get("paging") or {}).get("next"):
            break
        params = {**params, "after": after}
    return salida


def _entero_o_none(v):
    try:
        return int(v) if v not in (None, "", "0") else None
    except (TypeError, ValueError):
        return None


def sincronizar_estructura(db: Session, conexion: models.MetaAdsConexion) -> int:
    """Refresca la caché de campañas, conjuntos y anuncios (estado y presupuesto)."""
    token = decrypt_secret(conexion.encrypted_access_token)
    v, act = conexion.api_version, f"act_{conexion.ad_account_id}"
    base = "id,name,status,effective_status"
    listas = [
        ("campaign", _paginado(f"{act}/campaigns", token, v,
                               {"fields": base + ",daily_budget,lifetime_budget", "limit": "200"}), None),
        ("adset", _paginado(f"{act}/adsets", token, v,
                            {"fields": base + ",campaign_id,daily_budget,lifetime_budget", "limit": "200"}),
         "campaign_id"),
        ("ad", _paginado(f"{act}/ads", token, v, {"fields": base + ",adset_id", "limit": "200"}), "adset_id"),
    ]
    O = models.MetaAdsObjeto
    n = 0
    for nivel, items, campo_padre in listas:
        for it in items:
            oid = str(it.get("id") or "")
            if not oid:
                continue
            o = db.query(O).filter_by(conexion_id=conexion.id, nivel=nivel, objeto_id=oid).first()
            if o is None:
                o = O(conexion_id=conexion.id, nivel=nivel, objeto_id=oid, es_ejemplo=False)
                db.add(o)
            o.padre_id = str(it.get(campo_padre) or "") or None if campo_padre else None
            o.nombre = (it.get("name") or "")[:255] or None
            o.estado = it.get("status")
            o.estado_efectivo = it.get("effective_status")
            o.presupuesto_diario = _entero_o_none(it.get("daily_budget"))
            o.presupuesto_total = _entero_o_none(it.get("lifetime_budget"))
            o.actualizado_at = datetime.utcnow()
            n += 1
    return n


def filas_desde_insights(conexion: models.MetaAdsConexion, filas: list[dict]) -> list:
    """Como `guardar_insights`, pero sin tocar la base (para los parciales de hoy)."""
    salida = []
    for f in filas:
        if not f.get("ad_id"):
            continue
        salida.append(models.MetaAdsMetricaDiaria(
            conexion_id=conexion.id, fecha=date.fromisoformat(f["date_start"]),
            campaign_id=str(f.get("campaign_id") or ""), campaign_name=f.get("campaign_name"),
            adset_id=str(f.get("adset_id") or "") or None, adset_name=f.get("adset_name"),
            ad_id=str(f["ad_id"]), ad_name=f.get("ad_name"),
            impresiones=_entero(f.get("impressions")), alcance=_entero(f.get("reach")),
            clics=_entero(f.get("clicks")), clics_enlace=_entero(f.get("inline_link_clicks")),
            gasto=_decimal(f.get("spend")), conversaciones=_conversaciones(f.get("actions") or []),
            acciones=f.get("actions") or [],
        ))
    return salida


def sincronizar(
    db: Session, conexion: models.MetaAdsConexion, hoy: date, dias: int = DIAS_A_REPASAR,
) -> int:
    """Trae y guarda los últimos `dias` días cerrados (sin incluir hoy) y
    refresca la estructura de la cuenta (estados y presupuestos)."""
    hasta = hoy - timedelta(days=1)
    desde = hoy - timedelta(days=dias)
    try:
        filas = pedir_insights(conexion, desde, hasta)
        escritas = guardar_insights(db, conexion, filas)
        sincronizar_estructura(db, conexion)
        conexion.ultima_sincronizacion_at = datetime.utcnow()
        conexion.ultimo_error = None
        db.commit()
        return escritas
    except MetaAdsError as exc:
        db.rollback()
        conexion.ultimo_error = exc.mensaje[:255]
        db.commit()
        raise


def tick(db: Session, ahora_utc: Optional[datetime] = None) -> dict:
    """Sincroniza TODAS las conexiones activas (todas las cuentas que tengan una).

    Lo dispara el cron a las 2:00 a. m. de Colombia: trae el día anterior (y
    repasa dos más, porque Meta ajusta la atribución). Un error en una cuenta
    no frena a las otras. Si no hay nada que actualizar termina bien y lo dice
    en el log, para que «0 filas» no se confunda con una falla.
    """
    ahora = ahora_utc or datetime.utcnow()
    hoy = (ahora - timedelta(hours=5)).date()  # hora Colombia
    conexiones = db.query(models.MetaAdsConexion).filter_by(activo=True).all()
    if not conexiones:
        logger.info("meta ads tick: sin cuentas publicitarias conectadas; nada que actualizar (ok)")
        return {"conexiones_ok": 0, "conexiones_fallidas": 0, "filas": 0,
                "mensaje": "sin cuentas publicitarias conectadas"}
    ok = fallidas = filas = 0
    for conexion in conexiones:
        try:
            n = sincronizar(db, conexion, hoy)
            filas += n
            ok += 1
            if n:
                logger.info("meta ads tick: conexión %s, %s filas de anuncios actualizadas", conexion.id, n)
            else:
                logger.info("meta ads tick: conexión %s sin anuncios con actividad por actualizar (ok)",
                            conexion.id)
        except MetaAdsError as exc:
            logger.warning("meta ads tick: conexión %s falló: %s", conexion.id, exc.mensaje)
            fallidas += 1
        except Exception:
            logger.exception("meta ads: falló la sincronización de la conexión %s", conexion.id)
            db.rollback()
            fallidas += 1
    resultado = {"conexiones_ok": ok, "conexiones_fallidas": fallidas, "filas": filas}
    if not filas and not fallidas:
        resultado["mensaje"] = "sin anuncios por actualizar"
        logger.info("meta ads tick: terminó ok, sin anuncios por actualizar (%s cuentas revisadas)", ok)
    else:
        logger.info("meta ads tick: terminó (%s ok, %s con error, %s filas)", ok, fallidas, filas)
    return resultado


# ---------------------------------------------------------------------------
# Recomendaciones: qué hacer con cada anuncio
# ---------------------------------------------------------------------------
# Reglas fijas sobre los últimos 7 días de cada anuncio, contra el promedio de
# la cuenta. No mueven nada en Meta: dicen qué haría un trafficker mirando los
# números. Los umbrales son conservadores a propósito; con poco gasto no se
# recomienda nada (no hay señal).
PREFIJO_EJEMPLO = "ejemplo-"
MIN_IMPRESIONES = 1500


def recomendaciones(filas: list, max_items: int = 6) -> list[dict]:
    """`filas`: `MetaAdsMetricaDiaria` de la ventana (varios días, varios anuncios)."""
    por_ad: dict[str, dict] = {}
    for f in filas:
        a = por_ad.setdefault(f.ad_id, {
            "ad_id": f.ad_id, "anuncio": f.ad_name or f.ad_id, "campana": f.campaign_name,
            "gasto": Decimal("0"), "impresiones": 0, "clics": 0, "conversaciones": 0,
            "frecuencias": [],
        })
        a["gasto"] += f.gasto or 0
        a["impresiones"] += f.impresiones or 0
        a["clics"] += f.clics or 0
        a["conversaciones"] += f.conversaciones or 0
        if f.alcance:
            a["frecuencias"].append((f.impresiones or 0) / f.alcance)

    gasto_total = sum((a["gasto"] for a in por_ad.values()), Decimal("0"))
    conv_total = sum(a["conversaciones"] for a in por_ad.values())
    if not gasto_total:
        return []
    cpc_cuenta = float(gasto_total) / conv_total if conv_total else None

    salida: list[dict] = []
    for a in por_ad.values():
        g = float(a["gasto"])
        if a["impresiones"] < MIN_IMPRESIONES:
            continue
        costo = g / a["conversaciones"] if a["conversaciones"] else None
        frecuencia = (sum(a["frecuencias"]) / len(a["frecuencias"])) if a["frecuencias"] else 0
        ctr = 100 * a["clics"] / a["impresiones"]
        base = {"ad_id": a["ad_id"], "anuncio": a["anuncio"], "campana": a["campana"]}

        if cpc_cuenta and not a["conversaciones"] and g >= 2 * cpc_cuenta:
            salida.append({**base, "accion": "pausar", "prioridad": 1,
                           "motivo": f"Gastó ${g:,.0f} en 7 días sin una sola conversación".replace(",", ".")})
        elif cpc_cuenta and costo and costo >= 1.8 * cpc_cuenta:
            salida.append({**base, "accion": "pausar", "prioridad": 2,
                           "motivo": f"Cada conversación cuesta {costo / cpc_cuenta:.1f} veces el promedio de la cuenta"})
        elif cpc_cuenta and costo and costo <= 0.7 * cpc_cuenta and a["conversaciones"] >= 5:
            salida.append({**base, "accion": "escalar", "prioridad": 3,
                           "motivo": f"Conversaciones {round(100 * (1 - costo / cpc_cuenta))}% más baratas que el promedio"})
        if frecuencia >= 3:
            salida.append({**base, "accion": "renovar", "prioridad": 4,
                           "motivo": f"La misma persona lo ve {frecuencia:.1f} veces al día: se está gastando"})
        elif ctr < 0.6:
            salida.append({**base, "accion": "revisar", "prioridad": 5,
                           "motivo": f"Solo {ctr:.2f}% de clics: el texto o la imagen no engancha"})
    salida.sort(key=lambda r: r["prioridad"])
    return salida[:max_items]
