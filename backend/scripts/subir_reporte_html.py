"""Sube un reporte de conversaciones hecho aparte (HTML) a la ventana Reportes.

Para los reportes que no arma el cron, p. ej. los que Belfort hizo a mano
para Arranquemos Pues (`ventas/reportes/`). Queda `listo`, con `origen=manual`.
El HTML entra por la entrada estándar porque `ventas/` no está montada en el
contenedor (y no debe estarlo: tiene datos de prospectos).

Uso:
    docker compose -p wati exec -T backend python scripts/subir_reporte_html.py \
        --correo <correo-del-dueño-de-la-cuenta> \
        --desde 2026-10-19 --hasta 2026-10-24 \
        --titulo "Conversaciones 19 al 24 de octubre" \
        < ventas/reportes/conversaciones_arranquemos_2026-10-19_24.html

Idempotente por (cuenta, título): si ya existe uno manual con ese título, lo
reemplaza en vez de duplicarlo.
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

MAX_BYTES = 2_000_000


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--correo", required=True)
    p.add_argument("--desde", required=True, help="AAAA-MM-DD")
    p.add_argument("--hasta", required=True, help="AAAA-MM-DD")
    p.add_argument("--titulo", required=True)
    a = p.parse_args()

    html = sys.stdin.read()
    if not html.strip():
        print("No llegó HTML por la entrada estándar")
        return 1
    if len(html.encode("utf-8")) > MAX_BYTES:
        print("El HTML pasa de 2 MB")
        return 1
    desde, hasta = date.fromisoformat(a.desde), date.fromisoformat(a.hasta)
    if hasta < desde:
        print("--hasta es antes de --desde")
        return 1

    db = SessionLocal()
    try:
        owner = db.query(models.User).filter(models.User.correo == a.correo.lower()).first()
        team = owner and db.query(models.Team).filter_by(owner_user_id=owner.id).order_by(models.Team.id).first()
        if team is None:
            print("No hay una cuenta con ese correo")
            return 1
        R = models.ReporteSemanalConversaciones
        r = db.query(R).filter_by(
            team_id=team.id, origen=models.REPORTE_ORIGEN_MANUAL, titulo=a.titulo[:200],
        ).first()
        nuevo = r is None
        if nuevo:
            r = R(team_id=team.id, origen=models.REPORTE_ORIGEN_MANUAL, titulo=a.titulo[:200])
            db.add(r)
        r.semana_inicio, r.semana_fin = desde, hasta
        r.estado = models.REPORTE_LISTO
        r.html = html
        r.datos = None
        r.error = None
        r.generado_at = datetime.utcnow()
        db.commit()
        print(f"{'Subido' if nuevo else 'Reemplazado'}: reporte {r.id} team {team.id} "
              f"{desde}..{hasta} «{r.titulo}» ({len(html) // 1024} KB)")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
