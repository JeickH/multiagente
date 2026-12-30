"""TikTok: conexión de la cuenta (Login Kit) y publicación de videos
(Content Posting API, Direct Post y "enviar a borradores").

Solo la cuenta de Gloma lo usa (el router pasa todo por
`require_gloma_account`). Endpoints de TikTok verificados contra la
documentación vigente el 2026-12-30:

  autorizar   https://www.tiktok.com/v2/auth/authorize/
  token       POST https://open.tiktokapis.com/v2/oauth/token/      (form)
  revocar     POST https://open.tiktokapis.com/v2/oauth/revoke/     (form)
  usuario     GET  https://open.tiktokapis.com/v2/user/info/?fields=...
  creador     POST https://open.tiktokapis.com/v2/post/publish/creator_info/query/
  directo     POST https://open.tiktokapis.com/v2/post/publish/video/init/
  borrador    POST https://open.tiktokapis.com/v2/post/publish/inbox/video/init/
  estado      POST https://open.tiktokapis.com/v2/post/publish/status/fetch/

Duraciones según la doc vigente: el access token dura 2 h y el refresh 180
días (antes eran 24 h / 365 d); se usa siempre `expires_in` de la respuesta.
El refresh token ROTA en cada renovación: hay que guardar el nuevo.

Reglas de seguridad que aplican aquí:
  - Tokens cifrados con Fernet en `tiktok_conexiones`; ni en logs ni en
    respuestas (reglas #1, #2, #3).
  - El `state` del OAuth es aleatorio, de un solo uso, ligado al usuario que
    lo pidió y vence a los 10 min; en la base va solo su SHA-256.
  - Al cliente solo le llegan mensajes genéricos; el detalle de TikTok
    (código, `log_id`) va al log del servidor (regla #6).
  - El client secret viene de SSM por env var y no sale de este módulo.

El video NO pasa por la API (techos de Amplify ~4,4 MB y API Gateway 10 MB):
el navegador lo sube a S3 con un POST prefirmado y este módulo lo lee por
rangos y lo manda a TikTok por partes, en un hilo aparte porque API Gateway
corta las peticiones a los 30 s.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Optional
from urllib.parse import urlencode

import requests
from sqlalchemy import update
from sqlalchemy.orm import Session

from .. import models
from .crypto import decrypt_secret, encrypt_secret

logger = logging.getLogger(__name__)

AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
API = "https://open.tiktokapis.com/v2"
SCOPES = "user.info.basic,video.upload,video.publish"
TIMEOUT = 30

STATE_TTL = timedelta(minutes=10)
# Se renueva el access token si le quedan menos de esto.
MARGEN_RENOVACION = timedelta(minutes=5)

# Reglas de partes (doc "Media Transfer Guide" / "chunk restrictions"):
# cada parte entre 5 y 64 MB, la última absorbe el sobrante (hasta 128 MB),
# total = floor(tamaño / parte), entre 1 y 1.000 partes; un video de menos de
# 5 MB va entero. Con partes de 10 MB la última queda por debajo de 20 MB, que
# es lo que cabe holgado en la memoria de la task (0,5 GB).
CHUNK = 10 * 1024 * 1024
MIN_CHUNK = 5 * 1024 * 1024
# Techo de producto, no de TikTok (que acepta hasta 4 GB): la task sube con
# 0,25 vCPU y la URL de subida vence en 1 h.
MAX_BYTES = 500 * 1024 * 1024
TIPOS_VIDEO = {"video/mp4": "mp4", "video/quicktime": "mov", "video/webm": "webm"}
EXPIRA_SUBIDA_S3 = 15 * 60

PRIVACIDADES = ("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY")
TITULO_MAX = 2200

SONDEO_CADA = 5          # s; la doc permite 30 consultas/min por token
SONDEO_MAXIMO = 15 * 60  # s


class TikTokError(RuntimeError):
    """Error con mensaje YA sanitizado para el cliente."""

    def __init__(self, mensaje: str, status: int = 502):
        super().__init__(mensaje)
        self.status = status


class NoConfigurado(TikTokError):
    def __init__(self):
        super().__init__("La integración con TikTok no está configurada.", 503)


class NoConectada(TikTokError):
    def __init__(self):
        super().__init__("No hay una cuenta de TikTok conectada.", 409)


class _TokenInvalido(TikTokError):
    def __init__(self):
        super().__init__("La conexión con TikTok venció; vuelve a conectar la cuenta.", 409)


# Mensajes para la pantalla según el código de TikTok. Lo que no esté aquí
# sale con el genérico; el código real queda en el log.
_MENSAJES = {
    "privacy_level_option_mismatch": "Esa privacidad no está disponible para esta cuenta.",
    "unaudited_client_can_only_post_to_private_accounts":
        "Mientras la app no pase la auditoría de TikTok solo se puede publicar como «Solo yo».",
    "spam_risk_too_many_posts": "La cuenta llegó al límite diario de publicaciones; intenta más tarde.",
    "spam_risk_user_banned_from_posting": "TikTok no está dejando publicar a esta cuenta.",
    "spam_risk_too_many_pending_share":
        "Hay 5 borradores sin publicar en TikTok; publícalos o descártalos y vuelve a intentar.",
    "reached_active_user_cap": "TikTok llegó al tope diario de la app; intenta mañana.",
    "rate_limit_exceeded": "Demasiadas solicitudes seguidas a TikTok; espera un minuto.",
    "scope_not_authorized": "Falta un permiso de TikTok; vuelve a conectar la cuenta.",
}

_FALLAS = {
    "duration_check_failed": "TikTok rechazó la duración del video.",
    "file_format_check_failed": "TikTok no aceptó el formato del video.",
    "frame_rate_check_failed": "TikTok no aceptó la velocidad de cuadros del video.",
    "spam_risk_text": "TikTok marcó el texto de la publicación como riesgoso.",
    "spam_risk_too_many_posts": "La cuenta llegó al límite diario de publicaciones.",
    "auth_removed": "Se quitó el acceso de la app en TikTok durante la subida.",
}

GENERICO = "Error temporal al conectar con TikTok."


# ── configuración ────────────────────────────────────────────────────────────

def _client_key() -> str:
    return (os.getenv("TIKTOK_CLIENT_KEY") or "").strip()


def _client_secret() -> str:
    return (os.getenv("TIKTOK_CLIENT_SECRET") or "").strip()


def redirect_uri() -> str:
    # Debe coincidir EXACTO (con la barra final) con la registrada en TikTok.
    return (os.getenv("TIKTOK_REDIRECT_URI") or "https://glomacx.com/tiktok-auth/").strip()


def bucket() -> str:
    return (os.getenv("TIKTOK_BUCKET") or "").strip()


def configurado() -> bool:
    return bool(_client_key() and _client_secret())


def _exigir_configuracion() -> None:
    if not configurado():
        raise NoConfigurado()


# ── state del OAuth ──────────────────────────────────────────────────────────

def _hash(valor: str) -> str:
    return hashlib.sha256(valor.encode("utf-8")).hexdigest()


def crear_state(db: Session, user_id: int, team_id: int) -> str:
    """Un `state` nuevo para este usuario. Aprovecha para barrer los vencidos."""
    db.query(models.TikTokOauthState).filter(
        models.TikTokOauthState.expires_at < datetime.utcnow() - timedelta(days=1)
    ).delete(synchronize_session=False)
    valor = secrets.token_urlsafe(32)
    db.add(models.TikTokOauthState(
        state_hash=_hash(valor), user_id=user_id, team_id=team_id,
        expires_at=datetime.utcnow() + STATE_TTL,
    ))
    db.commit()
    return valor


def consumir_state(db: Session, valor: str, user_id: int) -> int:
    """Marca el `state` como usado y devuelve su team. Un solo UPDATE
    condicionado: dos callbacks simultáneos con el mismo state no pasan los
    dos. Falla si no existe, es de otro usuario, ya se usó o venció."""
    if not valor or len(valor) > 128:
        raise TikTokError("La autorización no es válida o ya venció; vuelve a conectar.", 400)
    ahora = datetime.utcnow()
    res = db.execute(
        update(models.TikTokOauthState)
        .where(
            models.TikTokOauthState.state_hash == _hash(valor),
            models.TikTokOauthState.user_id == user_id,
            models.TikTokOauthState.used_at.is_(None),
            models.TikTokOauthState.expires_at > ahora,
        )
        .values(used_at=ahora)
    )
    db.commit()
    if res.rowcount != 1:
        logger.warning("tiktok: state rechazado (inexistente, ajeno, usado o vencido) user_id=%s", user_id)
        raise TikTokError("La autorización no es válida o ya venció; vuelve a conectar.", 400)
    fila = db.query(models.TikTokOauthState).filter_by(state_hash=_hash(valor)).first()
    return fila.team_id


def url_autorizacion(state: str) -> str:
    _exigir_configuracion()
    return AUTH_URL + "?" + urlencode({
        "client_key": _client_key(),
        "scope": SCOPES,
        "response_type": "code",
        "redirect_uri": redirect_uri(),
        "state": state,
        # Mostrar siempre la pantalla de autorización: el revisor de TikTok
        # tiene que ver qué cuenta y qué permisos se conceden.
        "disable_auto_auth": 1,
    })


# ── HTTP con TikTok ──────────────────────────────────────────────────────────

def _oauth(datos: dict[str, str], que: str) -> dict[str, Any]:
    """POST form a /oauth/token/. Nunca loggea el cuerpo (lleva el secret)."""
    try:
        resp = requests.post(
            f"{API}/oauth/token/",
            data=datos,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=TIMEOUT,
        )
        cuerpo = resp.json()
    except (requests.RequestException, ValueError):
        logger.exception("tiktok: %s sin respuesta válida", que)
        raise TikTokError(GENERICO)
    if (
        resp.status_code >= 400 or cuerpo.get("error")
        or not cuerpo.get("access_token") or not cuerpo.get("refresh_token")
    ):
        logger.error(
            "tiktok: %s falló HTTP=%s error=%s log_id=%s",
            que, resp.status_code, cuerpo.get("error"), cuerpo.get("log_id"),
        )
        raise TikTokError("TikTok no aceptó la autorización; vuelve a conectar la cuenta.", 400)
    return cuerpo


def _api(metodo: str, ruta: str, token: str, que: str, **kwargs: Any) -> dict[str, Any]:
    """Llamada a la API v2 con `Authorization: Bearer`. Revisa `error.code`
    aunque venga HTTP 200 (la doc avisa que algunos errores llegan así)."""
    headers = {"Authorization": f"Bearer {token}"}
    if metodo == "post":
        headers["Content-Type"] = "application/json; charset=UTF-8"
    try:
        resp = requests.request(metodo.upper(), f"{API}{ruta}", headers=headers, timeout=TIMEOUT, **kwargs)
        cuerpo = resp.json()
    except (requests.RequestException, ValueError):
        logger.exception("tiktok: %s sin respuesta válida", que)
        raise TikTokError(GENERICO)
    error = cuerpo.get("error") or {}
    codigo = error.get("code") or ("ok" if resp.status_code < 400 else "desconocido")
    if resp.status_code >= 400 or codigo != "ok":
        logger.error(
            "tiktok: %s falló HTTP=%s code=%s msg=%s log_id=%s",
            que, resp.status_code, codigo, error.get("message"), error.get("log_id"),
        )
        if codigo == "access_token_invalid":
            raise _TokenInvalido()
        raise TikTokError(_MENSAJES.get(codigo, GENERICO), 502 if resp.status_code >= 500 else 400)
    return cuerpo.get("data") or {}


def _revocar(token: str) -> None:
    try:
        resp = requests.post(
            f"{API}/oauth/revoke/",
            data={"client_key": _client_key(), "client_secret": _client_secret(), "token": token},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=TIMEOUT,
        )
        if resp.status_code >= 400:
            logger.warning("tiktok: revocación HTTP=%s (se borra igual la conexión)", resp.status_code)
    except requests.RequestException:
        logger.warning("tiktok: no se pudo revocar el token (se borra igual la conexión)")


# ── conexión ─────────────────────────────────────────────────────────────────

def _guardar_tokens(conexion: models.TikTokConexion, tokens: dict[str, Any]) -> None:
    ahora = datetime.utcnow()
    conexion.encrypted_access_token = encrypt_secret(tokens["access_token"])
    conexion.encrypted_refresh_token = encrypt_secret(tokens["refresh_token"])
    conexion.access_expires_at = ahora + timedelta(seconds=int(tokens.get("expires_in") or 7200))
    conexion.refresh_expires_at = ahora + timedelta(
        seconds=int(tokens.get("refresh_expires_in") or 180 * 86400)
    )
    if tokens.get("scope"):
        conexion.scope = str(tokens["scope"])[:255]


def info_usuario(token: str) -> dict[str, Any]:
    datos = _api(
        "get", "/user/info/", token, "user.info",
        params={"fields": "open_id,avatar_url,display_name"},
    )
    return datos.get("user") or {}


def conectar(db: Session, team_id: int, user_id: int, code: str) -> models.TikTokConexion:
    """Cambia el `code` por tokens y guarda la conexión del team (cifrada)."""
    _exigir_configuracion()
    if not code or len(code) > 1024:
        raise TikTokError("La autorización no es válida; vuelve a conectar.", 400)
    tokens = _oauth({
        "client_key": _client_key(),
        "client_secret": _client_secret(),
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri(),
    }, "intercambio de code")
    concedidos = set((tokens.get("scope") or "").split(","))
    faltan = {"user.info.basic", "video.publish"} - concedidos
    if faltan:
        logger.warning("tiktok: el usuario no concedió %s", sorted(faltan))
        raise TikTokError(
            "Para publicar hay que aceptar todos los permisos que pide Gloma en TikTok.", 400
        )
    perfil = info_usuario(tokens["access_token"])

    nuevo_open_id = str(tokens.get("open_id") or perfil.get("open_id") or "")[:128]
    conexion = db.query(models.TikTokConexion).filter_by(team_id=team_id).first()
    if conexion is None:
        conexion = models.TikTokConexion(team_id=team_id)
        db.add(conexion)
    elif conexion.open_id and nuevo_open_id and conexion.open_id != nuevo_open_id:
        # Se cambió de cuenta: se revoca el acceso de la anterior. Si es la
        # MISMA cuenta no se revoca: revocar desconecta la app de esa cuenta
        # y tumbaría los tokens recién emitidos (re-auditoría, N1). El token
        # viejo vence solo en 2 h.
        try:
            _revocar(decrypt_secret(conexion.encrypted_access_token))
        except Exception:  # noqa: BLE001 — revocar es cortesía
            logger.warning("tiktok: no se pudo revocar el token anterior team_id=%s", team_id)
    conexion.open_id = nuevo_open_id
    conexion.display_name = (perfil.get("display_name") or "")[:255] or None
    conexion.avatar_url = perfil.get("avatar_url")
    conexion.conectada_por_user_id = user_id
    _guardar_tokens(conexion, tokens)
    db.commit()
    db.refresh(conexion)
    logger.info("tiktok: cuenta conectada team_id=%s", team_id)
    return conexion


def conexion_de(db: Session, team_id: int) -> Optional[models.TikTokConexion]:
    return db.query(models.TikTokConexion).filter_by(team_id=team_id).first()


def token_vigente(db: Session, team_id: int, *, forzar: bool = False) -> str:
    """Access token del team, renovándolo si está por vencer. La fila se
    bloquea (`FOR UPDATE`) para que dos renovaciones a la vez no se pisen:
    el refresh token rota y el que pierda la carrera quedaría con uno muerto."""
    conexion = (
        db.query(models.TikTokConexion).filter_by(team_id=team_id).with_for_update().first()
    )
    if conexion is None:
        db.rollback()
        raise NoConectada()
    ahora = datetime.utcnow()
    if not forzar and conexion.access_expires_at - MARGEN_RENOVACION > ahora:
        token = decrypt_secret(conexion.encrypted_access_token)
        db.commit()
        return token
    if conexion.refresh_expires_at <= ahora:
        db.rollback()
        raise _TokenInvalido()
    _exigir_configuracion()
    try:
        tokens = _oauth({
            "client_key": _client_key(),
            "client_secret": _client_secret(),
            "grant_type": "refresh_token",
            "refresh_token": decrypt_secret(conexion.encrypted_refresh_token),
        }, "renovación de token")
    except TikTokError:
        db.rollback()
        raise _TokenInvalido()
    _guardar_tokens(conexion, tokens)
    db.commit()
    logger.info("tiktok: access token renovado team_id=%s", team_id)
    return tokens["access_token"]


def _con_token(db: Session, team_id: int, fn: Callable[[str], Any]) -> Any:
    """Corre `fn(token)`; si TikTok dice que el token no sirve, renueva una
    vez y reintenta."""
    try:
        return fn(token_vigente(db, team_id))
    except _TokenInvalido:
        return fn(token_vigente(db, team_id, forzar=True))


def desconectar(db: Session, team_id: int) -> bool:
    conexion = conexion_de(db, team_id)
    if conexion is None:
        return False
    if configurado():
        try:
            _revocar(decrypt_secret(conexion.encrypted_access_token))
        except Exception:  # noqa: BLE001 — revocar es cortesía; borrar es lo que importa
            logger.warning("tiktok: no se pudo descifrar/revocar al desconectar team_id=%s", team_id)
    db.delete(conexion)
    db.commit()
    logger.info("tiktok: cuenta desconectada team_id=%s", team_id)
    return True


def info_creador(db: Session, team_id: int) -> dict[str, Any]:
    return _con_token(
        db, team_id,
        lambda t: _api("post", "/post/publish/creator_info/query/", t, "creator_info", data="{}"),
    )


# ── subida del navegador a S3 ────────────────────────────────────────────────

def _s3():
    import boto3
    from botocore.config import Config

    # `s3v4` explícito: botocore firma los POST con SigV2 si no se le dice, y
    # S3 los rechaza en buckets nuevos (gotcha del 27-ago-2026).
    return boto3.client(
        "s3", region_name=os.getenv("AWS_REGION", "sa-east-1"),
        config=Config(signature_version="s3v4"),
    )


_REFERENCIA = re.compile(r"^[0-9a-f]{32}$")


def _key(team_id: int, referencia: str) -> str:
    return f"tiktok/{int(team_id)}/{referencia}"


def preparar_subida(team_id: int, tamano: int, tipo: str) -> dict[str, Any]:
    if not bucket():
        raise TikTokError("La subida de videos no está configurada.", 503)
    if tipo not in TIPOS_VIDEO:
        raise TikTokError("El video debe ser MP4, MOV o WebM.", 400)
    if tamano <= 0 or tamano > MAX_BYTES:
        raise TikTokError(f"El video debe pesar como máximo {MAX_BYTES // (1024 * 1024)} MB.", 400)
    referencia = uuid.uuid4().hex
    firmado = _s3().generate_presigned_post(
        Bucket=bucket(),
        Key=_key(team_id, referencia),
        Fields={"Content-Type": tipo},
        # El tamaño exacto que declaró el navegador: S3 rechaza otro archivo.
        Conditions=[["content-length-range", tamano, tamano], {"Content-Type": tipo}],
        ExpiresIn=EXPIRA_SUBIDA_S3,
    )
    # Sin la URL ni los campos en el log: son la firma (regla #1).
    logger.info("tiktok: subida prefirmada team_id=%s ref=%s", team_id, referencia)
    return {"url": firmado["url"], "campos": firmado["fields"], "referencia": referencia}


def _objeto(team_id: int, referencia: str) -> tuple[int, str]:
    if not _REFERENCIA.match(referencia or ""):
        raise TikTokError("El video no es válido; súbelo de nuevo.", 400)
    try:
        cab = _s3().head_object(Bucket=bucket(), Key=_key(team_id, referencia))
    except Exception:  # noqa: BLE001
        logger.warning("tiktok: el objeto del video no está en S3 ref=%s", referencia)
        raise TikTokError("No encontramos el video subido; súbelo de nuevo.", 400)
    tipo = cab.get("ContentType") or "video/mp4"
    if tipo not in TIPOS_VIDEO:
        tipo = "video/mp4"
    return int(cab["ContentLength"]), tipo


def _duracion_real(team_id: int, referencia: str) -> Optional[float]:
    """Duración medida con ffprobe sobre una URL prefirmada corta. Si no hay
    ffprobe (desarrollo local) o falla, `None`: queda la que midió el navegador
    y, al final, la validación de TikTok."""
    if not shutil.which("ffprobe"):
        return None
    try:
        url = _s3().generate_presigned_url(
            "get_object", Params={"Bucket": bucket(), "Key": _key(team_id, referencia)}, ExpiresIn=300,
        )
        salida = subprocess.run(
            [
                "ffprobe", "-v", "error",
                # Solo HTTPS a S3 y solo contenedores de video: una lista HLS
                # disfrazada de MP4 no puede hacer que ffprobe salga a otra red.
                "-protocol_whitelist", "https,tls,tcp,crypto",
                "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm",
                "-show_entries", "format=duration", "-of", "json", url,
            ],
            capture_output=True, timeout=30, check=True,
        ).stdout
        return float(json.loads(salida)["format"]["duration"])
    except Exception:  # noqa: BLE001 — no se loggea el comando: lleva la URL firmada
        logger.warning("tiktok: ffprobe no pudo medir la duración ref=%s", referencia)
        return None


def _borrar_objeto(key: str) -> None:
    try:
        _s3().delete_object(Bucket=bucket(), Key=key)
    except Exception:  # noqa: BLE001 — la regla de ciclo de vida lo barre igual
        logger.warning("tiktok: no se pudo borrar el video de S3 (lo barre el ciclo de vida)")


# ── publicación ──────────────────────────────────────────────────────────────

def plan_partes(tamano: int) -> tuple[int, int]:
    """(chunk_size, total_chunk_count) según las reglas de TikTok."""
    if tamano <= 0:
        raise ValueError("tamaño inválido")
    if tamano < 2 * CHUNK:
        # Menos de 20 MB: va en una sola parte (TikTok acepta una sola de
        # hasta 64 MB, y < 5 MB es obligatorio entero).
        return tamano, 1
    return CHUNK, tamano // CHUNK


def rangos(tamano: int) -> list[tuple[int, int]]:
    """Rangos [inicio, fin] (inclusivos) de cada parte; la última absorbe el resto."""
    chunk, total = plan_partes(tamano)
    salida = []
    for i in range(total):
        inicio = i * chunk
        fin = tamano - 1 if i == total - 1 else inicio + chunk - 1
        salida.append((inicio, fin))
    return salida


@dataclass
class Opciones:
    modo: str                    # directo | borrador
    titulo: str
    privacy_level: Optional[str]
    permitir_comentarios: bool
    permitir_duo: bool
    permitir_stitch: bool
    marca_propia: bool           # "Your brand" → brand_organic_toggle
    contenido_de_marca: bool     # "Branded content" → brand_content_toggle
    duracion_seg: Optional[float]


def _validar(op: Opciones, creador: dict[str, Any]) -> None:
    if op.modo not in ("directo", "borrador"):
        raise TikTokError("Modo de publicación no válido.", 400)
    # TikTok cuenta en unidades UTF-16 (un emoji vale 2).
    if len((op.titulo or "").encode("utf-16-le")) // 2 > TITULO_MAX:
        raise TikTokError("El texto supera los 2.200 caracteres.", 400)
    maximo = creador.get("max_video_post_duration_sec")
    if maximo and op.duracion_seg and op.duracion_seg > float(maximo) + 0.5:
        raise TikTokError(f"El video dura más de lo que permite esta cuenta ({int(maximo)} s).", 400)
    if op.modo == "borrador":
        return
    opciones = creador.get("privacy_level_options") or []
    if not op.privacy_level or op.privacy_level not in opciones:
        raise TikTokError("Elige una privacidad de las que ofrece la cuenta.", 400)
    if op.contenido_de_marca and op.privacy_level == "SELF_ONLY":
        raise TikTokError("El contenido de marca no puede publicarse como «Solo yo».", 400)


def _cuerpo_init(op: Opciones, creador: dict[str, Any], tamano: int) -> dict[str, Any]:
    chunk, total = plan_partes(tamano)
    fuente = {
        "source": "FILE_UPLOAD", "video_size": tamano,
        "chunk_size": chunk, "total_chunk_count": total,
    }
    if op.modo == "borrador":
        return {"source_info": fuente}
    return {
        "post_info": {
            "title": op.titulo or "",
            "privacy_level": op.privacy_level,
            # Sin marcar en la pantalla = deshabilitado; y si el creador lo
            # tiene apagado en su app, se respeta.
            "disable_comment": (not op.permitir_comentarios) or bool(creador.get("comment_disabled")),
            "disable_duet": (not op.permitir_duo) or bool(creador.get("duet_disabled")),
            "disable_stitch": (not op.permitir_stitch) or bool(creador.get("stitch_disabled")),
            "brand_content_toggle": bool(op.contenido_de_marca),
            "brand_organic_toggle": bool(op.marca_propia),
        },
        "source_info": fuente,
    }


def iniciar_publicacion(
    db: Session, team_id: int, user_id: int, referencia: str, op: Opciones,
) -> models.TikTokPublicacion:
    """Valida, inicia el post en TikTok y deja la subida corriendo en un hilo."""
    _exigir_configuracion()
    # Bloquear la conexión del team serializa dos «Publicar» simultáneos.
    if db.query(models.TikTokConexion).filter_by(team_id=team_id).with_for_update().first() is None:
        db.rollback()
        raise NoConectada()
    # Una subida que lleva más de 1 h «en curso» murió con la task (Fargate
    # Spot): se cierra para que no quede colgada en la pantalla.
    db.query(models.TikTokPublicacion).filter(
        models.TikTokPublicacion.team_id == team_id,
        models.TikTokPublicacion.estado.in_(("subiendo", "procesando")),
        models.TikTokPublicacion.created_at <= datetime.utcnow() - timedelta(hours=1),
    ).update(
        {"estado": "fallido", "error": "Se interrumpió el envío; revisa la app de TikTok."},
        synchronize_session=False,
    )
    en_curso = (
        db.query(models.TikTokPublicacion)
        .filter(
            models.TikTokPublicacion.team_id == team_id,
            models.TikTokPublicacion.estado.in_(("subiendo", "procesando")),
            models.TikTokPublicacion.created_at > datetime.utcnow() - timedelta(hours=1),
        )
        .first()
    )
    if en_curso is not None:
        db.rollback()
        raise TikTokError("Ya hay un video en proceso; espera a que termine.", 409)

    tamano, tipo = _objeto(team_id, referencia)
    # La fila se reserva ANTES de soltar el bloqueo (el commit lo suelta):
    # así un segundo «Publicar» simultáneo ya la ve «en curso» y recibe 409.
    pub = models.TikTokPublicacion(
        team_id=team_id, user_id=user_id, modo=op.modo, s3_key=_key(team_id, referencia),
        video_size=tamano, titulo=op.titulo or None,
        privacy_level=op.privacy_level if op.modo == "directo" else None,
        opciones={
            "permitir_comentarios": op.permitir_comentarios, "permitir_duo": op.permitir_duo,
            "permitir_stitch": op.permitir_stitch, "marca_propia": op.marca_propia,
            "contenido_de_marca": op.contenido_de_marca,
        },
        estado="subiendo",
    )
    db.add(pub)
    db.commit()
    db.refresh(pub)

    try:
        creador = info_creador(db, team_id)
        real = _duracion_real(team_id, referencia)
        if real is not None:
            op.duracion_seg = real
        _validar(op, creador)

        ruta = "/post/publish/inbox/video/init/" if op.modo == "borrador" else "/post/publish/video/init/"
        cuerpo = _cuerpo_init(op, creador, tamano)
        datos = _con_token(
            db, team_id,
            lambda t: _api("post", ruta, t, f"init {op.modo}", data=json.dumps(cuerpo)),
        )
        if not datos.get("publish_id") or not datos.get("upload_url"):
            logger.error("tiktok: init sin publish_id/upload_url")
            raise TikTokError(GENERICO)
    except Exception:
        # No llegó a TikTok: la reserva no es una publicación, se quita.
        db.rollback()
        db.delete(pub)
        db.commit()
        raise

    pub.publish_id = str(datos["publish_id"])[:64]
    db.commit()
    db.refresh(pub)
    # La URL de subida es una credencial de un solo uso: viaja al hilo por
    # argumento, no se guarda ni se loggea.
    lanzar(_trabajo, pub.id, datos["upload_url"], tipo)
    return pub


def _lanzar_hilo(fn: Callable[..., None], *args: Any) -> None:
    threading.Thread(target=fn, args=args, daemon=True, name="tiktok-subida").start()


# Se reemplazan en los tests (hilo síncrono, sesión de SQLite).
lanzar: Callable[..., None] = _lanzar_hilo
dormir: Callable[[float], None] = time.sleep


def _sesion() -> Session:
    from ..database import SessionLocal

    return SessionLocal()


fabrica_sesion: Callable[[], Session] = _sesion


def _subir(pub: models.TikTokPublicacion, upload_url: str, tipo: str) -> None:
    s3 = _s3()
    for inicio, fin in rangos(int(pub.video_size)):
        parte = s3.get_object(
            Bucket=bucket(), Key=pub.s3_key, Range=f"bytes={inicio}-{fin}",
        )["Body"].read()
        try:
            resp = requests.put(
                upload_url,
                data=parte,
                headers={
                    "Content-Type": tipo,
                    "Content-Length": str(len(parte)),
                    "Content-Range": f"bytes {inicio}-{fin}/{pub.video_size}",
                },
                timeout=120,
            )
        except requests.RequestException as exc:
            # El mensaje de requests trae la URL con su upload_token: solo el
            # tipo de error va al log, y no se encadena la excepción.
            logger.error(
                "tiktok: subida de la parte %s-%s sin respuesta (%s) pub=%s",
                inicio, fin, type(exc).__name__, pub.id,
            )
            raise TikTokError("TikTok no recibió el video completo; intenta de nuevo.") from None
        if resp.status_code not in (200, 201, 206):
            logger.error(
                "tiktok: subida de la parte %s-%s falló HTTP=%s pub=%s",
                inicio, fin, resp.status_code, pub.id,
            )
            raise TikTokError("TikTok no recibió el video completo; intenta de nuevo.")


def _sondear(db: Session, pub: models.TikTokPublicacion) -> None:
    limite = time.monotonic() + SONDEO_MAXIMO
    fallos_seguidos = 0
    while time.monotonic() < limite:
        try:
            datos = _con_token(
                db, pub.team_id,
                lambda t: _api(
                    "post", "/post/publish/status/fetch/", t, "status",
                    data=json.dumps({"publish_id": pub.publish_id}),
                ),
            )
        except TikTokError:
            # Un 429 o un 5xx al consultar no significa que el post falló:
            # marcarlo fallido invitaría a publicarlo dos veces.
            db.rollback()
            fallos_seguidos += 1
            if fallos_seguidos >= 6:
                raise
            dormir(SONDEO_CADA * 2)
            continue
        fallos_seguidos = 0
        estado = datos.get("status")
        if estado == "PUBLISH_COMPLETE":
            pub.estado = "publicado"
            ids = datos.get("publicaly_available_post_id") or []
            pub.post_id = str(ids[0])[:64] if ids else None
            db.commit()
            return
        if estado == "SEND_TO_USER_INBOX":
            pub.estado = "en_borradores"
            db.commit()
            return
        if estado == "FAILED":
            razon = str(datos.get("fail_reason") or "")[:64]
            logger.error("tiktok: publicación fallida pub=%s fail_reason=%s", pub.id, razon)
            pub.estado = "fallido"
            pub.fail_reason = razon or None
            pub.error = _FALLAS.get(razon, "TikTok no pudo procesar el video.")
            db.commit()
            return
        if pub.estado != "procesando" and estado not in (None, "PROCESSING_UPLOAD"):
            pub.estado = "procesando"
            db.commit()
        dormir(SONDEO_CADA)
    pub.estado = "fallido"
    pub.error = "TikTok tardó demasiado en confirmar; revisa la app de TikTok."
    db.commit()


def _trabajo(pub_id: int, upload_url: str, tipo: str) -> None:
    db = fabrica_sesion()
    pub = None
    try:
        pub = db.get(models.TikTokPublicacion, pub_id)
        if pub is None:
            return
        _subir(pub, upload_url, tipo)
        pub.estado = "procesando"
        db.commit()
        _sondear(db, pub)
    except TikTokError as exc:
        db.rollback()
        if pub is not None:
            pub.estado = "fallido"
            pub.error = str(exc)[:255]
            db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("tiktok: error inesperado en la subida pub=%s", pub_id)
        db.rollback()
        if pub is not None:
            pub.estado = "fallido"
            pub.error = GENERICO
            db.commit()
    finally:
        if pub is not None:
            _borrar_objeto(pub.s3_key)
        db.close()
