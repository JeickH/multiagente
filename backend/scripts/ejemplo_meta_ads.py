"""Métricas de anuncios de EJEMPLO en la conexión de Meta de Gloma. Solo local.

Para ver la ventana «Anuncios Meta» llena sin tener campañas corriendo. Siembra
30 días de 3 campañas simuladas en la conexión que ya tenga el team de Gloma.
Cada anuncio tiene un patrón pensado para disparar una recomendación distinta:
uno barato que conviene escalar, uno que gasta sin conversaciones, uno con
frecuencia alta, uno caro y uno con pocos clics.

Todo lo sembrado lleva `campaign_id` con el prefijo `ejemplo-` y el nombre
empieza por «Ejemplo ·». La pantalla lo marca como datos simulados. El cron no
lo pisa (solo escribe los anuncios que existen en Meta), así que se borra a
mano:

    docker compose -p wati exec -T backend python scripts/ejemplo_meta_ads.py           # sembrar
    docker compose -p wati exec -T backend python scripts/ejemplo_meta_ads.py --borrar  # quitar
"""
from __future__ import annotations

import argparse
import hashlib
import math
import os
import random
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal

_RAIZ = (
    os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if "__file__" in globals()
    else "/app"
)
sys.path.insert(0, _RAIZ)

from app import models  # type: ignore  # noqa: E402
from app.database import SessionLocal  # type: ignore  # noqa: E402
from app.services.meta_ads import PREFIJO_EJEMPLO  # type: ignore  # noqa: E402

CORREO = "gloma@glomabeauty.com"
DIAS = 30

# (campaña, conjunto, anuncio, gasto diario COP, CTR %, conversión clic→chat %,
#  frecuencia diaria, cambio en los últimos 7 días)
ANUNCIOS = [
    ("Demo gratis para agencias", "Dueños de agencia 28-55", "Video testimonio de agencia", 45_000, 1.9, 14, 1.3, "igual"),
    ("Demo gratis para agencias", "Dueños de agencia 28-55", "Carrusel: responde en 5 segundos", 38_000, 1.4, 9, 1.4, "igual"),
    ("Demo gratis para agencias", "Intereses: turismo y viajes", "Imagen: precios del plan", 32_000, 1.1, 6, 1.5, "sin_chats"),
    ("Retargeting visitantes de la web", "Visitaron glomacx.com 30 días", "Video: así cierra el bot", 22_000, 2.4, 11, 3.6, "igual"),
    ("Retargeting visitantes de la web", "Visitaron glomacx.com 30 días", "Carrusel de funciones", 26_000, 1.2, 3, 2.2, "igual"),
    ("Colombia Travel Expo", "Asistentes y expositores", "Story: visítanos en el stand", 18_000, 0.45, 8, 1.6, "igual"),
    ("Colombia Travel Expo", "Asistentes y expositores", "Video corto del stand", 15_000, 1.6, 10, 1.4, "igual"),
]
CPM = 9_500  # COP por mil impresiones
PESO_DIA = [0.9, 1.0, 1.0, 1.05, 1.1, 1.2, 1.15]  # lunes..domingo


def _id(texto: str) -> str:
    # hashlib y no hash(): estable entre corridas (hash() cambia por proceso).
    return PREFIJO_EJEMPLO + hashlib.sha1(texto.encode()).hexdigest()[:10]


def main() -> int:
    if (os.getenv("APP_ENV", "") or "").lower() in ("production", "prod"):
        print("Solo local: este script no corre en producción")
        return 1
    p = argparse.ArgumentParser()
    p.add_argument("--borrar", action="store_true")
    a = p.parse_args()

    db = SessionLocal()
    try:
        owner = db.query(models.User).filter(models.User.correo == CORREO).one()
        team = db.query(models.Team).filter_by(owner_user_id=owner.id).order_by(models.Team.id).first()
        c = db.query(models.MetaAdsConexion).filter_by(team_id=team.id).first()
        if c is None:
            print("La cuenta de Gloma no tiene una cuenta publicitaria conectada")
            return 1
        M = models.MetaAdsMetricaDiaria
        borradas = (
            db.query(M).filter(M.conexion_id == c.id, M.campaign_id.like(PREFIJO_EJEMPLO + "%"))
            .delete(synchronize_session=False)
        )
        O = models.MetaAdsObjeto
        objetos_borrados = (
            db.query(O).filter(O.conexion_id == c.id, O.es_ejemplo.is_(True))
            .delete(synchronize_session=False)
        )
        if a.borrar:
            db.commit()
            print(f"Borradas {borradas} filas de métricas y {objetos_borrados} objetos de ejemplo "
                  "(la bitácora de acciones simuladas se conserva)")
            return 0

        # La estructura (para probar las acciones): todo activo, presupuesto
        # diario en los conjuntos, como en la mayoría de las cuentas.
        vistos = set()
        for camp, conjunto, anuncio, gasto_dia, *_ in ANUNCIOS:
            cid, sid, aid = _id(camp), _id(camp + conjunto), _id(camp + anuncio)
            if cid not in vistos:
                vistos.add(cid)
                db.add(O(conexion_id=c.id, nivel="campaign", objeto_id=cid, nombre=f"Ejemplo · {camp}",
                         estado="ACTIVE", estado_efectivo="ACTIVE", es_ejemplo=True))
            if sid not in vistos:
                vistos.add(sid)
                presupuesto = sum(g for cc, cj, _, g, *_ in ANUNCIOS if cc == camp and cj == conjunto)
                db.add(O(conexion_id=c.id, nivel="adset", objeto_id=sid, padre_id=cid, nombre=conjunto,
                         estado="ACTIVE", estado_efectivo="ACTIVE", es_ejemplo=True,
                         presupuesto_diario=int(round(presupuesto, -3))))
            db.add(O(conexion_id=c.id, nivel="ad", objeto_id=aid, padre_id=sid, nombre=anuncio,
                     estado="ACTIVE", estado_efectivo="ACTIVE", es_ejemplo=True))

        rnd = random.Random(20261222)
        hoy = (datetime.utcnow() - timedelta(hours=5)).date()
        filas = 0
        for camp, conjunto, anuncio, gasto_dia, ctr, conv, frec, giro in ANUNCIOS:
            for d in range(DIAS, 0, -1):
                fecha = hoy - timedelta(days=d)
                ultimos7 = d <= 7
                # crecen un poco en el mes; ruido de ±15 %
                factor = PESO_DIA[fecha.weekday()] * (0.85 + 0.3 * rnd.random()) * (1 + 0.15 * math.sin(d / 5))
                gasto = gasto_dia * factor
                imp = int(gasto / CPM * 1000)
                clics = int(imp * ctr / 100 * (0.8 + 0.4 * rnd.random()))
                tasa = 0 if (giro == "sin_chats" and ultimos7) else conv / 100
                chats = int(round(clics * tasa * (0.7 + 0.6 * rnd.random())))
                f = frec * (1.15 if ultimos7 and frec > 3 else 1)
                db.add(M(
                    conexion_id=c.id, fecha=fecha,
                    campaign_id=_id(camp), campaign_name=f"Ejemplo · {camp}",
                    adset_id=_id(camp + conjunto), adset_name=conjunto,
                    ad_id=_id(camp + anuncio), ad_name=anuncio,
                    impresiones=imp, alcance=max(1, int(imp / f)), clics=clics,
                    clics_enlace=int(clics * 0.85), gasto=Decimal(str(round(gasto))),
                    conversaciones=chats, acciones=[],
                ))
                filas += 1
        db.commit()
        print(f"Sembradas {filas} filas de ejemplo ({len(ANUNCIOS)} anuncios × {DIAS} días) "
              f"en la conexión {c.id} (act_{c.ad_account_id})")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
