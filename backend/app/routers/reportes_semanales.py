"""Reporte semanal de conversaciones — una ventana en cada cuenta.

  - `GET /reportes-semanales/access`         ¿esta sesión ve el módulo? (menú)
  - `GET /reportes-semanales/cuentas`        de qué cuentas puede ver reportes
  - `GET /reportes-semanales?team_id=`       los reportes de una cuenta, el más nuevo primero
  - `GET /reportes-semanales/{id}`           un reporte completo

Quién ve qué:
  * POR AHORA SOLO LA CUENTA DE GLOMA (decisión del CEO, 22-dic-2026). El
    owner de cada team verá los de su cuenta cuando se encienda
    `REPORTES_SEMANALES_PARA_TODOS=1`; la cola los sigue generando para todas
    las cuentas mientras tanto. Las asesoras nunca: el reporte las compara.
  * La cuenta de Gloma ve además los de las cuentas que ya supervisa en
    `/conversaciones` (`SUPERVISION_CUENTAS`), en modo lectura, si tienen al
    menos un reporte. Es la misma lista blanca, no una nueva.

El `team_id` y el `id` de la URL se validan SIEMPRE contra las cuentas
visibles: el de otra cuenta da 404 (no 403: no se confirma que exista).

La cola y el cálculo viven en `services/reporte_conversaciones.py`. Los
reportes `manual` traen `html` (hechos aparte y subidos con
`scripts/subir_reporte_html.py`); el frontend los muestra en un iframe aislado.
"""
from __future__ import annotations

import os
from datetime import date, datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import crud, models
from ..dependencies import get_current_user, get_db, require_gloma_account
from .supervision import cuentas_supervisadas

router = APIRouter(prefix="/reportes-semanales", tags=["reportes-semanales"])


class AccesoOut(BaseModel):
    allowed: bool


class CuentaOut(BaseModel):
    team_id: int
    nombre: str
    propia: bool


class ReporteResumenOut(BaseModel):
    id: int
    semana_inicio: date
    semana_fin: date
    estado: str
    origen: str
    titulo: Optional[str] = None
    creado_at: datetime
    generado_at: Optional[datetime] = None
    conversaciones_activas: Optional[int] = None
    conversaciones_sin_responder: Optional[int] = None


class ReporteOut(ReporteResumenOut):
    error: Optional[str] = None
    datos: Optional[dict] = None
    html: Optional[str] = None


def _es_gloma(db: Session, user: models.User) -> bool:
    try:
        require_gloma_account(user=user, db=db)
        return True
    except HTTPException:
        return False


def para_todos() -> bool:
    return (os.getenv("REPORTES_SEMANALES_PARA_TODOS") or "").strip().lower() in ("1", "true", "si", "sí")


def cuentas_visibles(db: Session, user: models.User) -> List[CuentaOut]:
    """La propia (si es owner) y, para Gloma, las supervisadas."""
    salida: List[CuentaOut] = []
    es_gloma = _es_gloma(db, user)
    if not es_gloma and not para_todos():
        return salida
    member = crud.get_membership_for_user(db, user)
    if member is not None and member.role == "owner":
        team = db.get(models.Team, member.team_id)
        if team is not None:
            salida.append(CuentaOut(team_id=team.id, nombre=team.nombre, propia=True))

    if es_gloma:
        for correo in cuentas_supervisadas():
            team = (
                db.query(models.Team)
                .join(models.User, models.User.id == models.Team.owner_user_id)
                .filter(models.User.correo == correo)
                .order_by(models.Team.id)
                .first()
            )
            # Solo las supervisadas que tienen algún reporte: la lista blanca
            # trae cuentas que no usan WhatsApp (o ya retiradas) y no tiene
            # sentido ofrecerlas en el selector para mostrar una lista vacía.
            tiene = team is not None and db.query(
                db.query(models.ReporteSemanalConversaciones)
                .filter(models.ReporteSemanalConversaciones.team_id == team.id)
                .exists()
            ).scalar()
            if tiene and all(c.team_id != team.id for c in salida):
                salida.append(CuentaOut(team_id=team.id, nombre=team.nombre, propia=False))
    return salida


def _ids_visibles(db: Session, user: models.User) -> List[int]:
    ids = [c.team_id for c in cuentas_visibles(db, user)]
    if not ids:
        raise HTTPException(status_code=403, detail="No tienes acceso a este módulo")
    return ids


def _resumen(r: models.ReporteSemanalConversaciones) -> dict:
    d = r.datos or {}
    return dict(
        id=r.id, semana_inicio=r.semana_inicio, semana_fin=r.semana_fin, estado=r.estado,
        origen=r.origen or models.REPORTE_ORIGEN_AUTOMATICO, titulo=r.titulo,
        creado_at=r.creado_at, generado_at=r.generado_at,
        conversaciones_activas=d.get("conversaciones_activas"),
        conversaciones_sin_responder=d.get("conversaciones_sin_responder"),
    )


@router.get("/access", response_model=AccesoOut)
def check_access(user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    return AccesoOut(allowed=bool(cuentas_visibles(db, user)))


@router.get("/cuentas", response_model=List[CuentaOut])
def listar_cuentas(user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    cuentas = cuentas_visibles(db, user)
    if not cuentas:
        raise HTTPException(status_code=403, detail="No tienes acceso a este módulo")
    return cuentas


@router.get("", response_model=List[ReporteResumenOut])
def listar(
    team_id: Optional[int] = Query(default=None),
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ids = _ids_visibles(db, user)
    elegido = ids[0] if team_id is None else team_id
    if elegido not in ids:
        raise HTTPException(status_code=404, detail="Cuenta no encontrada")
    R = models.ReporteSemanalConversaciones
    filas = (
        db.query(R).filter(R.team_id == elegido)
        .order_by(R.semana_inicio.desc(), R.semana_fin.desc(), R.id.desc())
        .limit(104).all()
    )
    return [ReporteResumenOut(**_resumen(r)) for r in filas]


@router.get("/{reporte_id}", response_model=ReporteOut)
def detalle(
    reporte_id: int,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    R = models.ReporteSemanalConversaciones
    r = db.query(R).filter(R.id == reporte_id, R.team_id.in_(_ids_visibles(db, user))).first()
    if r is None:
        raise HTTPException(status_code=404, detail="Reporte no encontrado")
    return ReporteOut(**_resumen(r), error=r.error, datos=r.datos, html=r.html)
