"""Anota a mano un reporte semanal de conversaciones en la cola.

El cron encola solo, los lunes, la semana que cerró. Este script es para lo
demás: una semana que se perdió o un reporte de ejemplo. No genera nada: deja
la fila `pendiente` y el próximo tick la toma (o se genera ya con `--generar`).

Uso:
    docker compose -p wati exec -T backend python scripts/encolar_reporte_semanal.py \
        --correo gloma@glomabeauty.com --semana 2026-12-07 [--generar]

`--semana` es el lunes; si se omite, la última semana completa.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime

_RAIZ = (
    os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if "__file__" in globals()
    else "/app"
)
sys.path.insert(0, _RAIZ)

from app import models  # type: ignore
from app.database import SessionLocal  # type: ignore
from app.services import reporte_conversaciones as svc  # type: ignore


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--correo", required=True, help="correo del owner de la cuenta")
    p.add_argument("--semana", help="lunes de la semana, AAAA-MM-DD")
    p.add_argument("--generar", action="store_true", help="generarlo ya, sin esperar el cron")
    a = p.parse_args()

    ahora = datetime.utcnow()
    lunes = date.fromisoformat(a.semana) if a.semana else svc.semana_cerrada(ahora)
    db = SessionLocal()
    try:
        owner = db.query(models.User).filter(models.User.correo == a.correo.lower()).first()
        team = owner and db.query(models.Team).filter_by(owner_user_id=owner.id).first()
        if team is None:
            print("No hay una cuenta con ese correo")
            return 1
        reporte, creado = svc.encolar(db, team.id, lunes)
        db.commit()
        print(f"{'Encolado' if creado else 'Ya estaba'}: reporte {reporte.id} "
              f"team {team.id} semana {reporte.semana_inicio}..{reporte.semana_fin} "
              f"estado={reporte.estado}")
        if a.generar:
            print(svc.procesar_pendientes(db, ahora, limite=50))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
