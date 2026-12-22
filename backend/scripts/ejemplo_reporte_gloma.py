"""Reporte semanal de EJEMPLO para la cuenta de Gloma, con datos simulados.

Para ver el formato del reporte con números que se parezcan a una semana de
verdad sin tener que esperarla. Solo local.

Cómo lo hace sin ensuciar nada:
  1. Dentro de UNA transacción crea conversaciones, mensajes y ventas
     simuladas en el team de Gloma (8 semanas, la última con más detalle).
  2. Corre el cálculo real (`reporte_conversaciones.generar`) sobre eso.
  3. Hace ROLLBACK: las conversaciones simuladas nunca quedan en la base, ni en
     la bandeja de `/mensajes`.
  4. Guarda solo el reporte, con el título «Ejemplo · datos simulados».

Los nombres son inventados y los teléfonos salen del prefijo reservado para
pruebas (570000…): ningún dato de una persona real (regla #8).

Uso:
    docker compose -p wati exec -T backend python scripts/ejemplo_reporte_gloma.py
"""
from __future__ import annotations

import os
import random
import sys
from datetime import date, datetime, timedelta

_RAIZ = (
    os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if "__file__" in globals()
    else "/app"
)
sys.path.insert(0, _RAIZ)

from app import models  # type: ignore  # noqa: E402
from app.database import SessionLocal  # type: ignore  # noqa: E402
from app.services import reporte_conversaciones as svc  # type: ignore  # noqa: E402

CORREO = "gloma@glomabeauty.com"
SEMANA = date(2026, 12, 7)
TITULO = "Ejemplo · datos simulados"
NOMBRES = [
    "Laura", "Andrés", "Camila", "Santiago", "Valentina", "Mateo", "Sofía", "Juan",
    "Mariana", "Felipe", "Daniela", "Tomás", "Paula", "Esteban", "Isabela", "Nicolás",
]
ASESORAS = ["Camila", "Julián"]
# Cuándo escriben: más de noche y el fin de semana, como un negocio de viajes.
PESO_HORA = [1, 1, 0, 0, 0, 0, 1, 2, 3, 4, 4, 4, 5, 5, 4, 4, 5, 6, 7, 9, 10, 9, 6, 3]
PESO_DIA = [5, 5, 6, 6, 8, 10, 9]


def _simular(db, team_id: int, rnd: random.Random) -> None:
    n = 0
    for atras in range(7, -1, -1):
        lunes = SEMANA - timedelta(days=7 * atras)
        # Crece semana a semana; la última baja un poco para que haya alerta.
        cuantas = [34, 38, 41, 45, 52, 58, 66, 57][7 - atras]
        for _ in range(cuantas):
            n += 1
            dia = rnd.choices(range(7), weights=PESO_DIA)[0]
            hora = rnd.choices(range(24), weights=PESO_HORA)[0]
            t = (datetime.combine(lunes + timedelta(days=dia), datetime.min.time())
                 + timedelta(hours=hora, minutes=rnd.randint(0, 59)) + svc.OFFSET_COLOMBIA)
            asesora = rnd.random() < 0.38
            conv = models.Conversation(
                team_id=team_id, contact_wa_id=f"570000{n:06d}",
                contact_name=f"{rnd.choice(NOMBRES)} (ejemplo)", status="open",
                assigned_to=rnd.choice(ASESORAS) if asesora else "bot",
                created_at=t, last_message_at=t,
            )
            db.add(conv)
            db.flush()
            msgs = []
            turnos = rnd.randint(2, 6)
            sin_responder = atras == 0 and rnd.random() < 0.12
            for i in range(turnos):
                msgs.append(("inbound", t, None))
                if sin_responder and i == turnos - 1:
                    break
                demora = timedelta(seconds=rnd.choice([4, 6, 9, 15, 40, 90, 200, 600, 2400, 9000]))
                t = t + demora
                msgs.append(("outbound", t, None))
                t = t + timedelta(minutes=rnd.randint(1, 25))
            if asesora and not sin_responder:
                t = t + timedelta(minutes=rnd.randint(10, 240))
                msgs.append(("outbound", t, 1))
                msgs.append(("inbound", t + timedelta(minutes=5), None))
                msgs.append(("outbound", t + timedelta(minutes=9), 1))
            for direccion, cuando, humano in msgs:
                db.add(models.Message(
                    conversation_id=conv.id, direction=direccion, content="(simulado)",
                    created_at=cuando, sent_by_user_id=humano,
                ))
            if atras == 0 and rnd.random() < 0.18:
                conv.abandono_at = t + timedelta(minutes=30)
            if atras == 0 and asesora and rnd.random() < 0.3:
                db.add(models.ConversationSale(
                    team_id=team_id, conversation_id=conv.id,
                    valor_cop=rnd.choice([890_000, 1_250_000, 1_780_000, 2_400_000]),
                    vendida_por=conv.assigned_to, created_at=t,
                ))
    db.flush()


def main() -> int:
    if (os.getenv("APP_ENV", "") or "").lower() in ("production", "prod"):
        print("Solo local: este script no corre en producción")
        return 1
    db = SessionLocal()
    try:
        owner = db.query(models.User).filter(models.User.correo == CORREO).one()
        team = db.query(models.Team).filter_by(owner_user_id=owner.id).order_by(models.Team.id).first()
        _simular(db, team.id, random.Random(20261207))
        datos = svc.generar(db, team.id, SEMANA, datetime.utcnow())
        db.rollback()  # las conversaciones simuladas no se quedan

        R = models.ReporteSemanalConversaciones
        r = db.query(R).filter_by(team_id=team.id, semana_inicio=SEMANA, origen="automatico").first()
        if r is None:
            r = R(team_id=team.id, semana_inicio=SEMANA, semana_fin=SEMANA + timedelta(days=6))
            db.add(r)
        r.titulo, r.datos, r.estado = TITULO, datos, models.REPORTE_LISTO
        r.generado_at, r.error = datetime.utcnow(), None
        db.commit()
        quedaron = db.query(models.Conversation).filter(
            models.Conversation.contact_wa_id.like("570000%"),
        ).count()
        print(f"Reporte {r.id}: {datos['conversaciones_activas']} conversaciones, "
              f"{datos['conversaciones_sin_responder']} sin responder, {datos['ventas']} ventas. "
              f"Conversaciones simuladas que quedaron en la base: {quedaron}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
