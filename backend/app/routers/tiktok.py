"""TikTok — publicar videos en la cuenta de Gloma (módulo interno).

Por decisión del CEO (2026-12-30) es SOLO de la cuenta de Gloma: todos los
endpoints pasan por `require_gloma_account` (más la membresía en el team de
Gloma) y cualquier otra cuenta —demos y administradoras incluidas— recibe 403
aunque tenga sesión válida.

Dentro del team de Gloma, conectar, desconectar, subir y publicar son solo
del owner (auditoría de seguridad 2026-12-30, M2): una asesora ve la cuenta y
el historial, pero no publica en el TikTok de la marca.

  GET   /tiktok/access                  ¿esta sesión ve el módulo? (menú y páginas)
  GET    /tiktok/connect                 URL de autorización con `state` de un solo uso
  POST   /tiktok/callback                code + state que trae /tiktok-auth/
  GET    /tiktok/cuenta                  nombre, avatar y creator_info (sin tokens)
  DELETE /tiktok/cuenta                  desconectar: revoca y borra los tokens
  POST   /tiktok/video/preparar          POST prefirmado para subir el video a S3
  POST   /tiktok/publicar                Direct Post o "enviar a borradores"
  GET    /tiktok/publicaciones           últimas publicaciones
  GET    /tiktok/publicaciones/{id}      en qué va una publicación

Ningún `...Out` lleva tokens (regla #2). Los errores salen genéricos; el
detalle va al log (regla #6).
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import models
from ..dependencies import GLOMA_EMAIL, get_current_user, get_db, require_gloma_account
from ..services import tiktok as svc

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tiktok", tags=["tiktok"])


def _miembro_gloma(db: Session, user: models.User) -> models.TeamMember:
    """La fila del usuario en el team DE GLOMA (no "su primer team"): alguien
    que esté en el de Gloma y en otro no debe resolver la conexión contra el
    equivocado."""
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
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No tienes acceso a este módulo")
    return member


def _team_gloma(db: Session, user: models.User, *, solo_owner: bool = False) -> int:
    """Team de Gloma del usuario. Con `solo_owner`, además exige ser el owner:
    conectar, desconectar, subir y publicar en el TikTok de la marca no lo
    hace una asesora (auditoría de seguridad 2026-12-30, M2). Ver el módulo y
    el historial sí lo puede cualquier miembro del team."""
    member = _miembro_gloma(db, user)
    # Owner por las dos vías: el rol del miembro Y ser el dueño del team, para
    # que un `role` mal sembrado no le dé el permiso a nadie (re-auditoría, N2).
    es_owner = member.role == "owner" and (
        db.query(models.Team.id).filter_by(id=member.team_id, owner_user_id=user.id).first() is not None
    )
    if solo_owner and not es_owner:
        logger.warning("tiktok: acción de owner pedida por user_id=%s role=%s", user.id, member.role)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo la administradora de la cuenta de Gloma puede hacer esto",
        )
    return member.team_id


def _http(exc: svc.TikTokError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


# ── schemas ──────────────────────────────────────────────────────────────────

class AccesoOut(BaseModel):
    allowed: bool
    puede_publicar: bool = False


class ConnectOut(BaseModel):
    url: str


class CallbackIn(BaseModel):
    # Sin min/max_length: un 422 de Pydantic devuelve el valor en `input`, y
    # aquí ese valor es el code. Se valida en el servicio.
    code: str
    state: str

    def __repr__(self) -> str:  # regla #1
        return "CallbackIn(code=<REDACTED>, state=<REDACTED>)"

    __str__ = __repr__


class CreadorOut(BaseModel):
    nickname: Optional[str] = None
    username: Optional[str] = None
    avatar_url: Optional[str] = None
    privacy_level_options: List[str] = []
    comment_disabled: bool = False
    duet_disabled: bool = False
    stitch_disabled: bool = False
    max_video_post_duration_sec: Optional[int] = None


class CuentaOut(BaseModel):
    conectada: bool
    display_name: Optional[str] = None
    avatar_url: Optional[str] = None
    conectada_at: Optional[datetime] = None
    creador: Optional[CreadorOut] = None
    # Si la cuenta está conectada pero no se pudo leer creator_info ahora.
    aviso: Optional[str] = None


class PrepararIn(BaseModel):
    tamano: int = Field(..., gt=0)
    tipo: str = Field(..., max_length=64)


class PrepararOut(BaseModel):
    url: str
    campos: dict
    referencia: str


class PublicarIn(BaseModel):
    referencia: str = Field(..., max_length=64)
    modo: Literal["directo", "borrador"] = "directo"
    titulo: str = Field("", max_length=4400)
    privacy_level: Optional[Literal[
        "PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY"
    ]] = None
    permitir_comentarios: bool = False
    permitir_duo: bool = False
    permitir_stitch: bool = False
    marca_propia: bool = False
    contenido_de_marca: bool = False
    duracion_seg: Optional[float] = Field(None, ge=0)


class PublicacionOut(BaseModel):
    id: int
    modo: str
    estado: str
    titulo: Optional[str] = None
    privacy_level: Optional[str] = None
    error: Optional[str] = None
    post_id: Optional[str] = None
    created_at: datetime
    updated_at: datetime


def _pub_out(p: models.TikTokPublicacion) -> PublicacionOut:
    return PublicacionOut(
        id=p.id, modo=p.modo, estado=p.estado, titulo=p.titulo, privacy_level=p.privacy_level,
        error=p.error, post_id=p.post_id, created_at=p.created_at, updated_at=p.updated_at,
    )


# ── endpoints ────────────────────────────────────────────────────────────────

@router.get("/access", response_model=AccesoOut)
def check_access(user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Lo consulta el menú y las páginas para no pintar nada a otra cuenta.
    Responde 200 siempre."""
    try:
        require_gloma_account(user=user, db=db)
        _miembro_gloma(db, user)
    except HTTPException:
        return AccesoOut(allowed=False)
    try:
        _team_gloma(db, user, solo_owner=True)
        puede = True
    except HTTPException:
        puede = False
    return AccesoOut(allowed=True, puede_publicar=puede)


@router.get("/connect", response_model=ConnectOut)
def connect(user: models.User = Depends(require_gloma_account), db: Session = Depends(get_db)):
    team_id = _team_gloma(db, user, solo_owner=True)
    if not svc.configurado():
        raise _http(svc.NoConfigurado())
    state = svc.crear_state(db, user.id, team_id)
    return ConnectOut(url=svc.url_autorizacion(state))


@router.post("/callback", response_model=CuentaOut)
def callback(
    body: CallbackIn,
    user: models.User = Depends(require_gloma_account),
    db: Session = Depends(get_db),
):
    team_id = _team_gloma(db, user, solo_owner=True)
    try:
        team_del_state = svc.consumir_state(db, body.state, user.id)
        if team_del_state != team_id:
            raise svc.TikTokError("La autorización no es válida o ya venció; vuelve a conectar.", 400)
        conexion = svc.conectar(db, team_id, user.id, body.code)
    except svc.TikTokError as exc:
        raise _http(exc)
    return CuentaOut(
        conectada=True, display_name=conexion.display_name, avatar_url=conexion.avatar_url,
        conectada_at=conexion.updated_at,
    )


@router.get("/cuenta", response_model=CuentaOut)
def cuenta(user: models.User = Depends(require_gloma_account), db: Session = Depends(get_db)):
    team_id = _team_gloma(db, user)
    conexion = svc.conexion_de(db, team_id)
    if conexion is None:
        return CuentaOut(conectada=False)
    salida = CuentaOut(
        conectada=True, display_name=conexion.display_name, avatar_url=conexion.avatar_url,
        conectada_at=conexion.updated_at,
    )
    try:
        # Se refresca el perfil en cada carga: la URL del avatar de TikTok vence.
        c = svc.info_creador(db, team_id)
        salida.creador = CreadorOut(
            nickname=c.get("creator_nickname"),
            username=c.get("creator_username"),
            avatar_url=c.get("creator_avatar_url"),
            privacy_level_options=[
                p for p in (c.get("privacy_level_options") or []) if p in svc.PRIVACIDADES
            ],
            comment_disabled=bool(c.get("comment_disabled")),
            duet_disabled=bool(c.get("duet_disabled")),
            stitch_disabled=bool(c.get("stitch_disabled")),
            max_video_post_duration_sec=c.get("max_video_post_duration_sec"),
        )
    except svc.TikTokError as exc:
        salida.aviso = str(exc)
    return salida


@router.delete("/cuenta")
def desconectar(user: models.User = Depends(require_gloma_account), db: Session = Depends(get_db)):
    team_id = _team_gloma(db, user, solo_owner=True)
    svc.desconectar(db, team_id)
    return {"ok": True}


@router.post("/video/preparar", response_model=PrepararOut)
def preparar(
    body: PrepararIn,
    user: models.User = Depends(require_gloma_account),
    db: Session = Depends(get_db),
):
    team_id = _team_gloma(db, user, solo_owner=True)
    try:
        return PrepararOut(**svc.preparar_subida(team_id, body.tamano, body.tipo))
    except svc.TikTokError as exc:
        raise _http(exc)


@router.post("/publicar", response_model=PublicacionOut)
def publicar(
    body: PublicarIn,
    user: models.User = Depends(require_gloma_account),
    db: Session = Depends(get_db),
):
    team_id = _team_gloma(db, user, solo_owner=True)
    op = svc.Opciones(
        modo=body.modo, titulo=body.titulo, privacy_level=body.privacy_level,
        permitir_comentarios=body.permitir_comentarios, permitir_duo=body.permitir_duo,
        permitir_stitch=body.permitir_stitch, marca_propia=body.marca_propia,
        contenido_de_marca=body.contenido_de_marca, duracion_seg=body.duracion_seg,
    )
    try:
        pub = svc.iniciar_publicacion(db, team_id, user.id, body.referencia, op)
    except svc.TikTokError as exc:
        raise _http(exc)
    return _pub_out(pub)


@router.get("/publicaciones", response_model=List[PublicacionOut])
def publicaciones(user: models.User = Depends(require_gloma_account), db: Session = Depends(get_db)):
    team_id = _team_gloma(db, user)
    filas = (
        db.query(models.TikTokPublicacion)
        .filter_by(team_id=team_id)
        .order_by(models.TikTokPublicacion.created_at.desc())
        .limit(10)
        .all()
    )
    return [_pub_out(p) for p in filas]


@router.get("/publicaciones/{pub_id}", response_model=PublicacionOut)
def publicacion(
    pub_id: int,
    user: models.User = Depends(require_gloma_account),
    db: Session = Depends(get_db),
):
    team_id = _team_gloma(db, user)
    pub = db.query(models.TikTokPublicacion).filter_by(id=pub_id, team_id=team_id).first()
    if pub is None:
        raise HTTPException(status_code=404, detail="No encontrada")
    return _pub_out(pub)
