"""Reporte semanal de conversaciones de cada cuenta, con su cola.

Cómo funciona:
  1. `encolar_semana_cerrada()` — los lunes (hora Colombia) anota en la cola la
     semana que acaba de cerrar (lunes a domingo) para cada cuenta que tuvo
     conversaciones de WhatsApp esa semana. La fila nace `pendiente`.
  2. `procesar_pendientes()` — toma las pendientes con `FOR UPDATE SKIP LOCKED`
     (dos ticks a la vez no generan la misma), calcula y las deja `listo`.
  3. `tick()` hace las dos cosas; lo llama `POST /internal/reportes-semanales/tick`
     desde el cron.

Encolar solo los lunes es a propósito: el día que se despliega no aparece de
golpe un reporte por cada cuenta de una semana vieja. Si un lunes se pierde
entero, la semana se encola a mano con `scripts/encolar_reporte_semanal.py`.

Fuente: `conversations` + `messages` (WhatsApp). El chat web no crea
conversaciones, así que no entra. Todo el cálculo es determinista, sin LLM: el
reporte tiene que poder regenerarse y dar lo mismo.

Las fechas de la base son UTC sin marcar; la semana es de lunes 00:00 a domingo
23:59 en Colombia (UTC-5, sin horario de verano), o sea de lunes 05:00 UTC a
lunes 05:00 UTC.
"""
from __future__ import annotations

import logging
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from statistics import median
from typing import Optional

from sqlalchemy.orm import Session

from .. import models

logger = logging.getLogger(__name__)

OFFSET_COLOMBIA = timedelta(hours=5)
MAX_INTENTOS = 3
MAX_PENDIENTES_EN_REPORTE = 25
SEMANAS_TENDENCIA = 8
# Tramos de la primera respuesta, en minutos: [desde, hasta).
TRAMOS_RESPUESTA = [
    ("< 1 min", 0, 1),
    ("1–5 min", 1, 5),
    ("5–30 min", 5, 30),
    ("30 min–2 h", 30, 120),
    ("> 2 h", 120, float("inf")),
]
NOTA = "nota_interna"


# ---------------------------------------------------------------------------
# Semanas
# ---------------------------------------------------------------------------

def hoy_colombia(ahora_utc: datetime) -> date:
    return (ahora_utc - OFFSET_COLOMBIA).date()


def semana_cerrada(ahora_utc: datetime) -> date:
    """El lunes de la última semana completa (lunes a domingo) en Colombia."""
    hoy = hoy_colombia(ahora_utc)
    lunes_actual = hoy - timedelta(days=hoy.weekday())
    return lunes_actual - timedelta(days=7)


def rango_utc(lunes: date) -> tuple[datetime, datetime]:
    inicio = datetime.combine(lunes, datetime.min.time()) + OFFSET_COLOMBIA
    return inicio, inicio + timedelta(days=7)


def _a_colombia(dt: datetime) -> datetime:
    return dt - OFFSET_COLOMBIA


# ---------------------------------------------------------------------------
# Cola
# ---------------------------------------------------------------------------

def encolar(db: Session, team_id: int, lunes: date) -> tuple[models.ReporteSemanalConversaciones, bool]:
    """Anota (team, semana) en la cola. Idempotente: si ya está, no la toca."""
    if lunes.weekday() != 0:
        raise ValueError("la semana empieza en lunes")
    existente = (
        db.query(models.ReporteSemanalConversaciones)
        .filter_by(team_id=team_id, semana_inicio=lunes, origen=models.REPORTE_ORIGEN_AUTOMATICO)
        .first()
    )
    if existente is not None:
        return existente, False
    reporte = models.ReporteSemanalConversaciones(
        team_id=team_id,
        semana_inicio=lunes,
        semana_fin=lunes + timedelta(days=6),
        estado=models.REPORTE_PENDIENTE,
        intentos=0,
    )
    db.add(reporte)
    db.flush()
    return reporte, True


def _teams_con_actividad(db: Session, inicio: datetime, fin: datetime) -> list[int]:
    filas = (
        db.query(models.Conversation.team_id)
        .join(models.Message, models.Message.conversation_id == models.Conversation.id)
        .filter(models.Message.created_at >= inicio, models.Message.created_at < fin)
        .distinct()
        .all()
    )
    return sorted(t for (t,) in filas)


def encolar_semana_cerrada(db: Session, ahora_utc: datetime) -> int:
    """Los lunes, encola la semana que cerró para cada cuenta con actividad."""
    if hoy_colombia(ahora_utc).weekday() != 0:
        return 0
    lunes = semana_cerrada(ahora_utc)
    inicio, fin = rango_utc(lunes)
    nuevos = 0
    for team_id in _teams_con_actividad(db, inicio, fin):
        _, creado = encolar(db, team_id, lunes)
        nuevos += int(creado)
    db.commit()
    return nuevos


def procesar_pendientes(db: Session, ahora_utc: datetime, limite: int = 5) -> dict:
    listos = fallidos = 0
    for _ in range(limite):
        reporte = (
            db.query(models.ReporteSemanalConversaciones)
            .filter(models.ReporteSemanalConversaciones.estado == models.REPORTE_PENDIENTE)
            .order_by(models.ReporteSemanalConversaciones.id.asc())
            .with_for_update(skip_locked=True)
            .first()
        )
        if reporte is None:
            break
        reporte_id = reporte.id
        try:
            reporte.datos = generar(db, reporte.team_id, reporte.semana_inicio, ahora_utc)
            reporte.estado = models.REPORTE_LISTO
            reporte.error = None
            reporte.generado_at = ahora_utc
            db.commit()
            listos += 1
        except Exception:
            # El detalle va al log; en la fila queda un mensaje genérico (regla #6).
            logger.exception("reporte semanal %s falló", reporte_id)
            db.rollback()
            reporte = db.get(models.ReporteSemanalConversaciones, reporte_id)
            reporte.intentos = (reporte.intentos or 0) + 1
            reporte.error = "No se pudo generar el reporte"
            if reporte.intentos >= MAX_INTENTOS:
                reporte.estado = models.REPORTE_ERROR
                fallidos += 1
            db.commit()
            if reporte.estado == models.REPORTE_PENDIENTE:
                # Se reintenta en el próximo tick, no en este mismo bucle.
                break
    return {"listos": listos, "fallidos": fallidos}


def tick(db: Session, ahora_utc: Optional[datetime] = None, limite: int = 5) -> dict:
    ahora = ahora_utc or datetime.utcnow()
    encolados = encolar_semana_cerrada(db, ahora)
    resultado = procesar_pendientes(db, ahora, limite=limite)
    pendientes = (
        db.query(models.ReporteSemanalConversaciones)
        .filter(models.ReporteSemanalConversaciones.estado == models.REPORTE_PENDIENTE)
        .count()
    )
    return {"encolados": encolados, **resultado, "pendientes": pendientes}


# ---------------------------------------------------------------------------
# Cálculo
# ---------------------------------------------------------------------------

def _contacto(conv: models.Conversation) -> str:
    """Nombre del contacto, o el teléfono enmascarado si no hay nombre."""
    nombre = (conv.contact_name or "").strip()
    # Sin nombre de perfil, WhatsApp a veces manda el número como nombre.
    if nombre and sum(ch.isdigit() for ch in nombre) < 7:
        return nombre
    wa = conv.contact_wa_id or "".join(ch for ch in nombre if ch.isdigit())
    return f"…{wa[-4:]}" if len(wa) >= 4 else "Sin nombre"


def _resumen_rango(db: Session, team_id: int, inicio: datetime, fin: datetime) -> dict:
    """Los conteos básicos, para comparar contra la semana anterior."""
    mensajes = (
        db.query(models.Message.conversation_id, models.Message.direction, models.Message.message_type)
        .join(models.Conversation, models.Conversation.id == models.Message.conversation_id)
        .filter(
            models.Conversation.team_id == team_id,
            models.Message.created_at >= inicio,
            models.Message.created_at < fin,
        )
        .all()
    )
    reales = [m for m in mensajes if m.message_type != NOTA]
    nuevas = (
        db.query(models.Conversation)
        .filter(
            models.Conversation.team_id == team_id,
            models.Conversation.created_at >= inicio,
            models.Conversation.created_at < fin,
        )
        .count()
    )
    return {
        "conversaciones_activas": len({m.conversation_id for m in reales}),
        "conversaciones_nuevas": nuevas,
        "mensajes_entrantes": sum(1 for m in reales if m.direction == "inbound"),
    }


def generar(db: Session, team_id: int, lunes: date, ahora_utc: datetime) -> dict:
    inicio, fin = rango_utc(lunes)

    mensajes = (
        db.query(models.Message)
        .join(models.Conversation, models.Conversation.id == models.Message.conversation_id)
        .filter(
            models.Conversation.team_id == team_id,
            models.Message.created_at >= inicio,
            models.Message.created_at < fin,
        )
        .order_by(models.Message.created_at.asc(), models.Message.id.asc())
        .all()
    )
    reales = [m for m in mensajes if m.message_type != NOTA]

    por_conv: dict[int, list[models.Message]] = defaultdict(list)
    for m in reales:
        por_conv[m.conversation_id].append(m)

    convs = {}
    if por_conv:
        convs = {
            c.id: c
            for c in db.query(models.Conversation)
            .filter(models.Conversation.id.in_(list(por_conv)))
            .all()
        }

    nuevas = (
        db.query(models.Conversation)
        .filter(
            models.Conversation.team_id == team_id,
            models.Conversation.created_at >= inicio,
            models.Conversation.created_at < fin,
        )
        .all()
    )

    entrantes = [m for m in reales if m.direction == "inbound"]
    salientes = [m for m in reales if m.direction == "outbound"]
    del_bot = [m for m in salientes if m.sent_by_user_id is None and m.status != "failed"]
    de_asesor = [m for m in salientes if m.sent_by_user_id is not None and m.status != "failed"]
    fallidos = [m for m in salientes if m.status == "failed"]

    # Primera respuesta: del primer mensaje del cliente en la semana a la
    # primera respuesta (bot o asesora) que le sigue.
    esperas_min: list[float] = []
    sin_responder = []
    con_asesor = 0
    con_respuesta = 0
    nunca_respondidas = 0
    for conv_id, lista in por_conv.items():
        primero_in = next((m for m in lista if m.direction == "inbound"), None)
        if primero_in is not None:
            resp = next(
                (
                    m for m in lista
                    if m.direction == "outbound"
                    and m.status != "failed"
                    and m.created_at >= primero_in.created_at
                    and m.id != primero_in.id
                ),
                None,
            )
            if resp is not None:
                esperas_min.append((resp.created_at - primero_in.created_at).total_seconds() / 60)
            else:
                nunca_respondidas += 1
        if any(m.direction == "outbound" and m.status != "failed" for m in lista):
            con_respuesta += 1
        if any(m.direction == "outbound" and m.sent_by_user_id is not None for m in lista):
            con_asesor += 1
        ultimo = lista[-1]
        if ultimo.direction == "inbound":
            conv = convs.get(conv_id)
            sin_responder.append({
                "conversacion_id": conv_id,
                "contacto": _contacto(conv) if conv else "Sin nombre",
                "asignada_a": (conv.assigned_to if conv else None) or "bot",
                "ultimo_mensaje_at": ultimo.created_at.isoformat() + "Z",
                "horas_esperando": round((fin - ultimo.created_at).total_seconds() / 3600, 1),
            })
    sin_responder.sort(key=lambda p: p["horas_esperando"], reverse=True)

    por_dia = []
    for i in range(7):
        dia = lunes + timedelta(days=i)
        por_dia.append({
            "fecha": dia.isoformat(),
            "nuevas": sum(1 for c in nuevas if _a_colombia(c.created_at).date() == dia),
            "entrantes": sum(1 for m in entrantes if _a_colombia(m.created_at).date() == dia),
            "salientes": sum(
                1 for m in del_bot + de_asesor if _a_colombia(m.created_at).date() == dia
            ),
        })

    horas = Counter(_a_colombia(m.created_at).hour for m in entrantes)
    # Día (0 = lunes) × hora en Colombia: cuándo escriben los clientes.
    mapa_calor = [[0] * 24 for _ in range(7)]
    for m in entrantes:
        local = _a_colombia(m.created_at)
        mapa_calor[local.weekday()][local.hour] += 1
    hora_pico = horas.most_common(1)[0][0] if horas else None

    asignadas = Counter((c.assigned_to or "bot") for c in convs.values())

    abandonadas = (
        db.query(models.Conversation)
        .filter(
            models.Conversation.team_id == team_id,
            models.Conversation.abandono_at >= inicio,
            models.Conversation.abandono_at < fin,
        )
        .count()
    )

    ventas = (
        db.query(models.ConversationSale)
        .filter(
            models.ConversationSale.team_id == team_id,
            models.ConversationSale.created_at >= inicio,
            models.ConversationSale.created_at < fin,
            models.ConversationSale.anulada_at.is_(None),
        )
        .all()
    )

    activas = len(por_conv)
    anterior = _resumen_rango(db, team_id, inicio - timedelta(days=7), inicio)

    tendencia = []
    for atras in range(SEMANAS_TENDENCIA - 1, 0, -1):
        lunes_i = lunes - timedelta(days=7 * atras)
        ini_i, fin_i = rango_utc(lunes_i)
        r = anterior if atras == 1 else _resumen_rango(db, team_id, ini_i, fin_i)
        tendencia.append({"semana": lunes_i.isoformat(), **r})
    tendencia.append({
        "semana": lunes.isoformat(), "conversaciones_activas": activas,
        "conversaciones_nuevas": len(nuevas), "mensajes_entrantes": len(entrantes),
    })

    distribucion = [
        {"rango": etiqueta, "conversaciones": sum(1 for e in esperas_min if lo <= e < hi)}
        for etiqueta, lo, hi in TRAMOS_RESPUESTA
    ] + [{"rango": "Sin respuesta", "conversaciones": nunca_respondidas}]

    embudo = [
        {"etapa": "Escribieron", "valor": activas},
        {"etapa": "Recibieron respuesta", "valor": con_respuesta},
        {"etapa": "Hablaron con una asesora", "valor": con_asesor},
        {"etapa": "Compraron", "valor": len(ventas)},
    ]

    return {
        "semana_inicio": lunes.isoformat(),
        "semana_fin": (lunes + timedelta(days=6)).isoformat(),
        "conversaciones_activas": activas,
        "conversaciones_nuevas": len(nuevas),
        "mensajes_entrantes": len(entrantes),
        "mensajes_bot": len(del_bot),
        "mensajes_asesor": len(de_asesor),
        "mensajes_fallidos": len(fallidos),
        "conversaciones_con_asesor": con_asesor,
        "conversaciones_sin_responder": len(sin_responder),
        "conversaciones_abandonadas": abandonadas,
        "ventas": len(ventas),
        "ventas_valor_cop": int(sum(v.valor_cop or 0 for v in ventas)),
        "primera_respuesta_mediana_min": round(median(esperas_min), 1) if esperas_min else None,
        "respondidas_en_5_min_pct": (
            round(100 * sum(1 for e in esperas_min if e <= 5) / len(esperas_min))
            if esperas_min else None
        ),
        "hora_pico": hora_pico,
        "por_dia": por_dia,
        "por_asignacion": [
            {"nombre": nombre, "conversaciones": n} for nombre, n in asignadas.most_common()
        ],
        "pendientes": sin_responder[:MAX_PENDIENTES_EN_REPORTE],
        "semana_anterior": anterior,
        "embudo": embudo,
        "distribucion_respuesta": distribucion,
        "mapa_calor": mapa_calor,
        "tendencia": tendencia,
        "alertas": alertas(
            activas=activas, anterior=anterior["conversaciones_activas"],
            sin_responder=sin_responder, pct_5min=(
                round(100 * sum(1 for e in esperas_min if e <= 5) / len(esperas_min))
                if esperas_min else None
            ),
            ventas=len(ventas), ventas_cop=int(sum(v.valor_cop or 0 for v in ventas)),
            abandonadas=abandonadas,
        ),
        "generado_at": ahora_utc.isoformat() + "Z",
    }


def _cop(valor: int) -> str:
    return "$" + f"{valor:,}".replace(",", ".")


def alertas(*, activas, anterior, sin_responder, pct_5min, ventas, ventas_cop, abandonadas) -> list[dict]:
    """Hasta 3 frases cortas con lo que hay que mirar primero.

    Reemplaza el párrafo de conclusiones: reglas fijas sobre los números, así
    el reporte se lee en 10 segundos y dos corridas dicen lo mismo. Primero lo
    malo (es lo que pide acción), después lo bueno.
    """
    malas: list[dict] = []
    buenas: list[dict] = []
    if sin_responder:
        mas = max(p["horas_esperando"] for p in sin_responder)
        malas.append({"tono": "malo", "texto": (
            f"{len(sin_responder)} sin responder al cierre; la más antigua lleva {mas:g} h"
        )})
    if anterior:
        cambio = round(100 * (activas - anterior) / anterior)
        if cambio <= -15:
            malas.append({"tono": "malo", "texto": f"Las conversaciones bajaron {abs(cambio)}% frente a la semana anterior"})
        elif cambio >= 15:
            buenas.append({"tono": "bueno", "texto": f"Las conversaciones subieron {cambio}% frente a la semana anterior"})
    if pct_5min is not None:
        if pct_5min < 80:
            malas.append({"tono": "malo", "texto": f"Solo el {pct_5min}% recibió respuesta en menos de 5 min"})
        else:
            buenas.append({"tono": "bueno", "texto": f"El {pct_5min}% recibió respuesta en menos de 5 min"})
    if activas and abandonadas / activas >= 0.25:
        malas.append({"tono": "malo", "texto": f"{abandonadas} de {activas} conversaciones quedaron abandonadas"})
    if ventas:
        buenas.append({"tono": "bueno", "texto": f"{ventas} {'venta' if ventas == 1 else 'ventas'} por {_cop(ventas_cop)}"})
    return (malas + buenas)[:3]
