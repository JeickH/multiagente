"""TikTok: conexión (OAuth) y publicación de videos en la cuenta de Gloma.

Lo que se protege:
  - El portero: SOLO la cuenta de Gloma (y su team) entra; cualquier otra
    cuenta recibe 403 en todos los endpoints, y `/access` le dice que no.
  - El `state` del OAuth: inválido, reusado, de otro usuario o vencido → 400.
  - Los tokens: cifrados en la base, nunca en una respuesta ni en el log.
  - La renovación: si el access token venció se renueva solo y se guarda el
    refresh token NUEVO (rota en cada renovación).
  - La publicación: las reglas de partes de TikTok, los flags que eligió el
    usuario, y que una privacidad que no ofrece la cuenta o "contenido de
    marca" en "Solo yo" se rechacen antes de llamar a TikTok.
  - Los errores al cliente salen genéricos (regla #6).

TikTok y S3 van mockeados: sin red ni credenciales.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.dependencies import get_current_user, get_db
from app.routers import tiktok as r_tiktok
from app.services import tiktok as svc

GLOMA = "gloma@glomabeauty.com"
OTRA = "demo.otra@test.com"
ACCESS = "act.ACCESS-TOKEN-SECRETO-1"
REFRESH = "rft.REFRESH-TOKEN-SECRETO-1"


# ── fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def engine():
    from app.database import Base

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def db(engine):
    sesion = sessionmaker(bind=engine)()
    yield sesion
    sesion.close()


@pytest.fixture(autouse=True)
def _config(monkeypatch, engine):
    monkeypatch.setenv("TIKTOK_CLIENT_KEY", "clave-de-prueba")
    monkeypatch.setenv("TIKTOK_CLIENT_SECRET", "secreto-de-prueba")
    monkeypatch.setenv("TIKTOK_REDIRECT_URI", "https://glomacx.com/tiktok-auth/")
    monkeypatch.setenv("TIKTOK_BUCKET", "bucket-de-prueba")
    # La subida corre en el mismo hilo y con la misma base del test.
    monkeypatch.setattr(svc, "lanzar", lambda fn, *a: fn(*a))
    monkeypatch.setattr(svc, "dormir", lambda s: None)
    monkeypatch.setattr(svc, "fabrica_sesion", lambda: sessionmaker(bind=engine)())
    monkeypatch.setattr(svc.shutil, "which", lambda _: None)  # sin ffprobe


def _cuenta(db, correo, doc, rol="owner", team=None):
    user = crud.create_user(db, schemas.UserCreate(
        nombre=correo.split("@")[0], correo=correo, tipo_documento="CC",
        documento=doc, password="Clave-De-Prueba-1",
    ))
    if team is None:
        team = models.Team(nombre=correo, owner_user_id=user.id)
        db.add(team)
        db.flush()
    db.add(models.TeamMember(team_id=team.id, user_id=user.id, role=rol))
    db.commit()
    return user, team


@pytest.fixture
def gloma(db):
    return _cuenta(db, GLOMA, "1")


@pytest.fixture
def otra(db):
    return _cuenta(db, OTRA, "2")


def _cliente(db, user):
    app = FastAPI()
    app.include_router(r_tiktok.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app)


class _Resp:
    def __init__(self, status, cuerpo=None):
        self.status_code = status
        self._cuerpo = cuerpo if cuerpo is not None else {}

    def json(self):
        return self._cuerpo


def _tokens(access=ACCESS, refresh=REFRESH):
    return {
        "access_token": access, "refresh_token": refresh, "expires_in": 7200,
        "refresh_expires_in": 15552000, "open_id": "open-123",
        "scope": "user.info.basic,video.upload,video.publish", "token_type": "Bearer",
    }


CREADOR = {
    "creator_avatar_url": "https://p16.tiktokcdn.com/a.jpg",
    "creator_username": "gloma_app",
    "creator_nickname": "Gloma",
    "privacy_level_options": ["SELF_ONLY"],
    "comment_disabled": False, "duet_disabled": True, "stitch_disabled": False,
    "max_video_post_duration_sec": 600,
}


class FakeTikTok:
    """Responde como la API de TikTok y anota lo que se le pidió."""

    def __init__(self):
        self.oauth = []
        self.api = []
        self.puts = []
        self.revocados = []
        self.estados = ["PROCESSING_UPLOAD", "PUBLISH_COMPLETE"]
        self.siguiente_token = _tokens()

    def post(self, url, data=None, headers=None, timeout=None):
        if url.endswith("/oauth/token/"):
            self.oauth.append(dict(data))
            return _Resp(200, self.siguiente_token)
        if url.endswith("/oauth/revoke/"):
            self.revocados.append(data["token"])
            return _Resp(200, {})
        raise AssertionError(url)

    def request(self, metodo, url, headers=None, timeout=None, params=None, data=None):
        self.api.append({"metodo": metodo, "url": url, "auth": headers["Authorization"],
                         "body": json.loads(data) if data else None})
        ok = {"code": "ok", "message": "", "log_id": "x"}
        if url.endswith("/user/info/"):
            return _Resp(200, {"data": {"user": {"open_id": "open-123", "display_name": "Gloma",
                                                  "avatar_url": "https://p16.tiktokcdn.com/a.jpg"}},
                               "error": ok})
        if url.endswith("/creator_info/query/"):
            return _Resp(200, {"data": CREADOR, "error": ok})
        if url.endswith("/video/init/"):
            return _Resp(200, {"data": {"publish_id": "v_pub_file~v2.1",
                                        "upload_url": "https://open-upload.tiktokapis.com/u/1"},
                               "error": ok})
        if url.endswith("/status/fetch/"):
            estado = self.estados.pop(0)
            return _Resp(200, {"data": {"status": estado}, "error": ok})
        raise AssertionError(url)

    def put(self, url, data=None, headers=None, timeout=None):
        self.puts.append({"len": len(data), **headers})
        return _Resp(206 if len(self.puts) < 99 else 201)


@pytest.fixture
def tiktok(monkeypatch):
    fake = FakeTikTok()
    monkeypatch.setattr(svc.requests, "post", fake.post)
    monkeypatch.setattr(svc.requests, "request", fake.request)
    monkeypatch.setattr(svc.requests, "put", fake.put)
    return fake


class FakeS3:
    def __init__(self, tamano=1000, tipo="video/mp4"):
        self.tamano = tamano
        self.tipo = tipo
        self.rangos = []
        self.borrados = []
        self.firmados = []

    def generate_presigned_post(self, Bucket, Key, Fields, Conditions, ExpiresIn):
        self.firmados.append({"Key": Key, "Conditions": Conditions})
        return {"url": f"https://{Bucket}.s3.amazonaws.com/", "fields": {"key": Key, **Fields}}

    def head_object(self, Bucket, Key):
        return {"ContentLength": self.tamano, "ContentType": self.tipo}

    def get_object(self, Bucket, Key, Range):
        inicio, fin = (int(x) for x in Range.removeprefix("bytes=").split("-"))
        self.rangos.append((inicio, fin))

        class _B:
            def read(_self):
                return b"\0" * (fin - inicio + 1)

        return {"Body": _B()}

    def delete_object(self, Bucket, Key):
        self.borrados.append(Key)


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(svc, "_s3", lambda: fake)
    return fake


def _conectar(db, team, user, *, vence_en=timedelta(hours=2)):
    from app.services.crypto import encrypt_secret

    db.add(models.TikTokConexion(
        team_id=team.id, open_id="open-123", display_name="Gloma",
        encrypted_access_token=encrypt_secret(ACCESS), encrypted_refresh_token=encrypt_secret(REFRESH),
        access_expires_at=datetime.utcnow() + vence_en,
        refresh_expires_at=datetime.utcnow() + timedelta(days=180),
        conectada_por_user_id=user.id,
    ))
    db.commit()


# ── portero ──────────────────────────────────────────────────────────────────

RUTAS = [
    ("get", "/tiktok/connect", None),
    ("post", "/tiktok/callback", {"code": "c", "state": "s"}),
    ("get", "/tiktok/cuenta", None),
    ("delete", "/tiktok/cuenta", None),
    ("post", "/tiktok/video/preparar", {"tamano": 10, "tipo": "video/mp4"}),
    ("post", "/tiktok/publicar", {"referencia": "a" * 32, "privacy_level": "SELF_ONLY"}),
    ("get", "/tiktok/publicaciones", None),
    ("get", "/tiktok/publicaciones/1", None),
]


@pytest.mark.parametrize("metodo,ruta,cuerpo", RUTAS)
def test_otra_cuenta_recibe_403_en_todo(db, gloma, otra, tiktok, s3, metodo, ruta, cuerpo):
    _conectar(db, gloma[1], gloma[0])
    c = _cliente(db, otra[0])
    resp = c.request(metodo, ruta, json=cuerpo)
    assert resp.status_code == 403
    assert resp.json() == {"detail": "No tienes acceso a este módulo"}
    assert tiktok.api == [] and tiktok.oauth == []  # no se llamó a TikTok


def test_access_solo_para_gloma_y_su_team(db, gloma, otra):
    asesora, _ = _cuenta(db, "asesora@test.com", "3", rol="agent", team=gloma[1])
    assert _cliente(db, gloma[0]).get("/tiktok/access").json() == {"allowed": True, "puede_publicar": True}
    assert _cliente(db, asesora).get("/tiktok/access").json() == {"allowed": True, "puede_publicar": False}
    assert _cliente(db, otra[0]).get("/tiktok/access").json() == {"allowed": False, "puede_publicar": False}


ESCRITURAS = [r for r in RUTAS if r[1] in (
    "/tiktok/connect", "/tiktok/callback", "/tiktok/video/preparar", "/tiktok/publicar",
) or (r[0] == "delete")]


@pytest.mark.parametrize("metodo,ruta,cuerpo", ESCRITURAS)
def test_asesora_del_team_de_gloma_no_conecta_ni_publica(db, gloma, tiktok, s3, metodo, ruta, cuerpo):
    _conectar(db, gloma[1], gloma[0])
    asesora, _ = _cuenta(db, "asesora@test.com", "3", rol="agent", team=gloma[1])
    resp = _cliente(db, asesora).request(metodo, ruta, json=cuerpo)
    assert resp.status_code == 403
    assert tiktok.api == [] and tiktok.oauth == []
    assert db.query(models.TikTokConexion).count() == 1


def test_asesora_si_ve_la_cuenta_y_el_historial(db, gloma, tiktok):
    _conectar(db, gloma[1], gloma[0])
    asesora, _ = _cuenta(db, "asesora@test.com", "3", rol="agent", team=gloma[1])
    c = _cliente(db, asesora)
    assert c.get("/tiktok/cuenta").status_code == 200
    assert c.get("/tiktok/publicaciones").status_code == 200


# ── OAuth ────────────────────────────────────────────────────────────────────

def _url_connect(db, user):
    resp = _cliente(db, user).get("/tiktok/connect")
    assert resp.status_code == 200
    return urlparse(resp.json()["url"])


def test_connect_arma_la_url_y_guarda_solo_el_hash_del_state(db, gloma):
    url = _url_connect(db, gloma[0])
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://www.tiktok.com/v2/auth/authorize/"
    assert q["client_key"] == "clave-de-prueba"
    assert q["redirect_uri"] == "https://glomacx.com/tiktok-auth/"
    assert q["response_type"] == "code"
    assert q["scope"] == "user.info.basic,video.upload,video.publish"
    assert len(q["state"]) >= 32
    fila = db.query(models.TikTokOauthState).one()
    assert fila.state_hash == hashlib.sha256(q["state"].encode()).hexdigest()
    assert q["state"] not in repr(fila)


def test_connect_sin_configuracion_da_503(db, gloma, monkeypatch):
    monkeypatch.delenv("TIKTOK_CLIENT_SECRET")
    assert _cliente(db, gloma[0]).get("/tiktok/connect").status_code == 503


def _state(db, user):
    return parse_qs(_url_connect(db, user).query)["state"][0]


def test_callback_guarda_los_tokens_cifrados_y_no_los_devuelve(db, gloma, tiktok, caplog):
    caplog.set_level(logging.DEBUG)
    state = _state(db, gloma[0])
    resp = _cliente(db, gloma[0]).post("/tiktok/callback", json={"code": "code-1", "state": state})
    assert resp.status_code == 200, resp.text
    assert resp.json()["conectada"] is True and resp.json()["display_name"] == "Gloma"
    assert ACCESS not in resp.text and REFRESH not in resp.text

    intercambio = tiktok.oauth[0]
    assert intercambio["grant_type"] == "authorization_code"
    assert intercambio["redirect_uri"] == "https://glomacx.com/tiktok-auth/"
    assert intercambio["code"] == "code-1"

    con = db.query(models.TikTokConexion).one()
    assert ACCESS not in con.encrypted_access_token and REFRESH not in con.encrypted_refresh_token
    from app.services.crypto import decrypt_secret
    assert decrypt_secret(con.encrypted_access_token) == ACCESS
    assert decrypt_secret(con.encrypted_refresh_token) == REFRESH
    assert "REDACTED" in repr(con) and ACCESS not in repr(con)
    for texto in (ACCESS, REFRESH, "secreto-de-prueba", "code-1", state):
        assert texto not in caplog.text


def test_state_reusado_se_rechaza(db, gloma, tiktok):
    c = _cliente(db, gloma[0])
    state = _state(db, gloma[0])
    assert c.post("/tiktok/callback", json={"code": "c", "state": state}).status_code == 200
    resp = c.post("/tiktok/callback", json={"code": "c", "state": state})
    assert resp.status_code == 400
    assert len(tiktok.oauth) == 1  # el segundo ni llegó a TikTok


def test_state_invalido_de_otro_usuario_o_vencido_se_rechaza(db, gloma, tiktok):
    asesora, _ = _cuenta(db, "asesora@test.com", "3", rol="agent", team=gloma[1])
    c = _cliente(db, gloma[0])
    assert c.post("/tiktok/callback", json={"code": "c", "state": "inventado"}).status_code == 400

    ajeno = svc.crear_state(db, asesora.id, gloma[1].id)
    assert c.post("/tiktok/callback", json={"code": "c", "state": ajeno}).status_code == 400

    vencido = _state(db, gloma[0])
    db.query(models.TikTokOauthState).update({"expires_at": datetime.utcnow() - timedelta(seconds=1)})
    db.commit()
    assert c.post("/tiktok/callback", json={"code": "c", "state": vencido}).status_code == 400
    assert tiktok.oauth == []


def test_callback_sin_todos_los_permisos_no_conecta(db, gloma, tiktok):
    tiktok.siguiente_token = {**_tokens(), "scope": "user.info.basic"}
    resp = _cliente(db, gloma[0]).post("/tiktok/callback", json={"code": "c", "state": _state(db, gloma[0])})
    assert resp.status_code == 400
    assert db.query(models.TikTokConexion).count() == 0


def test_error_de_tiktok_sale_generico(db, gloma, monkeypatch, caplog):
    monkeypatch.setattr(svc.requests, "post", lambda *a, **k: _Resp(400, {
        "error": "invalid_request",
        "error_description": "Redirect_uri is not matched; internal host 10.1.2.3",
        "log_id": "LOG123",
    }))
    resp = _cliente(db, gloma[0]).post("/tiktok/callback", json={"code": "c", "state": _state(db, gloma[0])})
    assert resp.status_code == 400
    assert "10.1.2.3" not in resp.text and "Redirect_uri" not in resp.text
    assert "LOG123" in caplog.text  # el detalle útil queda server-side


def test_desconectar_revoca_y_borra(db, gloma, tiktok):
    _conectar(db, gloma[1], gloma[0])
    assert _cliente(db, gloma[0]).delete("/tiktok/cuenta").status_code == 200
    assert db.query(models.TikTokConexion).count() == 0
    assert tiktok.revocados == [ACCESS]


# ── renovación ───────────────────────────────────────────────────────────────

def test_token_vencido_se_renueva_y_guarda_el_refresh_nuevo(db, gloma, tiktok):
    from app.services.crypto import decrypt_secret

    _conectar(db, gloma[1], gloma[0], vence_en=timedelta(minutes=-1))
    tiktok.siguiente_token = _tokens(access="act.NUEVO", refresh="rft.NUEVO")
    resp = _cliente(db, gloma[0]).get("/tiktok/cuenta")
    assert resp.status_code == 200
    assert tiktok.oauth[0]["grant_type"] == "refresh_token"
    assert tiktok.oauth[0]["refresh_token"] == REFRESH
    assert tiktok.api[-1]["auth"] == "Bearer act.NUEVO"
    con = db.query(models.TikTokConexion).one()
    db.refresh(con)
    assert decrypt_secret(con.encrypted_refresh_token) == "rft.NUEVO"
    assert con.access_expires_at > datetime.utcnow() + timedelta(hours=1)


def test_token_vigente_no_se_renueva(db, gloma, tiktok):
    _conectar(db, gloma[1], gloma[0])
    cuerpo = _cliente(db, gloma[0]).get("/tiktok/cuenta").json()
    assert tiktok.oauth == []
    assert cuerpo["creador"]["privacy_level_options"] == ["SELF_ONLY"]
    assert cuerpo["creador"]["duet_disabled"] is True
    assert "token" not in json.dumps(cuerpo).lower()


def test_refresh_vencido_pide_reconectar(db, gloma, tiktok):
    _conectar(db, gloma[1], gloma[0], vence_en=timedelta(minutes=-1))
    db.query(models.TikTokConexion).update({"refresh_expires_at": datetime.utcnow() - timedelta(days=1)})
    db.commit()
    cuerpo = _cliente(db, gloma[0]).get("/tiktok/cuenta").json()
    assert cuerpo["conectada"] is True and cuerpo["creador"] is None
    assert "vuelve a conectar" in cuerpo["aviso"]
    assert tiktok.oauth == []


# ── subida y publicación ─────────────────────────────────────────────────────

def test_plan_de_partes_cumple_las_reglas_de_tiktok():
    mb = 1024 * 1024
    assert svc.plan_partes(3 * mb) == (3 * mb, 1)            # < 5 MB: entero
    assert svc.plan_partes(19 * mb) == (19 * mb, 1)
    chunk, total = svc.plan_partes(50_000_123)
    assert (chunk, total) == (10 * mb, 4)
    r = svc.rangos(50_000_123)
    assert r[0] == (0, 10 * mb - 1) and r[-1][1] == 50_000_122
    assert all(fin - ini + 1 >= 5 * mb for ini, fin in r)
    assert r[-1][1] - r[-1][0] + 1 <= 128 * mb
    assert sum(fin - ini + 1 for ini, fin in r) == 50_000_123


def test_preparar_firma_la_subida_en_la_carpeta_del_team(db, gloma, s3):
    resp = _cliente(db, gloma[0]).post("/tiktok/video/preparar", json={"tamano": 1234, "tipo": "video/mp4"})
    assert resp.status_code == 200
    firmado = s3.firmados[0]
    assert firmado["Key"] == f"tiktok/{gloma[1].id}/{resp.json()['referencia']}"
    assert ["content-length-range", 1234, 1234] in firmado["Conditions"]


def test_preparar_rechaza_tipo_y_tamano(db, gloma, s3):
    c = _cliente(db, gloma[0])
    assert c.post("/tiktok/video/preparar", json={"tamano": 10, "tipo": "image/png"}).status_code == 400
    assert c.post("/tiktok/video/preparar",
                  json={"tamano": svc.MAX_BYTES + 1, "tipo": "video/mp4"}).status_code == 400


def _publicar(db, user, **cambios):
    cuerpo = {"referencia": "a" * 32, "modo": "directo", "titulo": "Hola #gloma",
              "privacy_level": "SELF_ONLY", "duracion_seg": 12, **cambios}
    return _cliente(db, user).post("/tiktok/publicar", json=cuerpo)


def test_direct_post_sube_por_partes_y_queda_publicado(db, gloma, tiktok, s3):
    s3.tamano = 50_000_123
    _conectar(db, gloma[1], gloma[0])
    resp = _publicar(db, gloma[0], permitir_comentarios=True, marca_propia=True)
    assert resp.status_code == 200, resp.text

    init = next(a for a in tiktok.api if a["url"].endswith("/post/publish/video/init/"))
    post_info, fuente = init["body"]["post_info"], init["body"]["source_info"]
    assert post_info["privacy_level"] == "SELF_ONLY"
    assert post_info["disable_comment"] is False
    assert post_info["disable_duet"] is True and post_info["disable_stitch"] is True
    assert post_info["brand_organic_toggle"] is True and post_info["brand_content_toggle"] is False
    assert fuente == {"source": "FILE_UPLOAD", "video_size": 50_000_123,
                      "chunk_size": 10 * 1024 * 1024, "total_chunk_count": 4}

    assert [p["Content-Range"] for p in tiktok.puts] == [
        f"bytes {i}-{f}/50000123" for i, f in svc.rangos(50_000_123)
    ]
    pub = db.query(models.TikTokPublicacion).one()
    db.refresh(pub)
    assert pub.estado == "publicado"
    assert s3.borrados == [pub.s3_key]  # el video no se queda en S3
    assert _cliente(db, gloma[0]).get(f"/tiktok/publicaciones/{pub.id}").json()["estado"] == "publicado"


def test_borrador_usa_el_endpoint_de_inbox(db, gloma, tiktok, s3):
    _conectar(db, gloma[1], gloma[0])
    tiktok.estados = ["SEND_TO_USER_INBOX"]
    resp = _publicar(db, gloma[0], modo="borrador", privacy_level=None)
    assert resp.status_code == 200, resp.text
    init = next(a for a in tiktok.api if a["url"].endswith("/inbox/video/init/"))
    assert "post_info" not in init["body"]
    pub = db.query(models.TikTokPublicacion).one()
    db.refresh(pub)
    assert pub.estado == "en_borradores"


def test_privacidad_que_no_ofrece_la_cuenta_se_rechaza(db, gloma, tiktok, s3):
    _conectar(db, gloma[1], gloma[0])
    resp = _publicar(db, gloma[0], privacy_level="PUBLIC_TO_EVERYONE")
    assert resp.status_code == 400
    assert not any(a["url"].endswith("/video/init/") for a in tiktok.api)


def test_sin_privacidad_elegida_se_rechaza(db, gloma, tiktok, s3):
    _conectar(db, gloma[1], gloma[0])
    assert _publicar(db, gloma[0], privacy_level=None).status_code == 400


def test_contenido_de_marca_no_puede_ser_solo_yo(db, gloma, tiktok, s3):
    _conectar(db, gloma[1], gloma[0])
    resp = _publicar(db, gloma[0], contenido_de_marca=True)
    assert resp.status_code == 400 and "Solo yo" in resp.json()["detail"]


def test_video_mas_largo_que_el_maximo_se_rechaza(db, gloma, tiktok, s3):
    _conectar(db, gloma[1], gloma[0])
    assert _publicar(db, gloma[0], duracion_seg=601).status_code == 400


def test_publicar_sin_conexion_da_409(db, gloma, tiktok, s3):
    assert _publicar(db, gloma[0]).status_code == 409


def test_fallo_de_tiktok_queda_con_mensaje_generico(db, gloma, tiktok, s3, monkeypatch):
    _conectar(db, gloma[1], gloma[0])
    tiktok.estados = ["FAILED"]
    original = tiktok.request

    def con_falla(metodo, url, **kw):
        resp = original(metodo, url, **kw)
        if url.endswith("/status/fetch/"):
            resp._cuerpo["data"]["fail_reason"] = "file_format_check_failed"
        return resp

    monkeypatch.setattr(svc.requests, "request", con_falla)
    assert _publicar(db, gloma[0]).status_code == 200
    pub = db.query(models.TikTokPublicacion).one()
    db.refresh(pub)
    assert pub.estado == "fallido" and pub.error == "TikTok no aceptó el formato del video."


def test_referencia_con_ruta_se_rechaza(db, gloma, tiktok, s3):
    _conectar(db, gloma[1], gloma[0])
    assert _publicar(db, gloma[0], referencia="../2/" + "a" * 27).status_code == 400


# ── regresiones de la auditoría de seguridad (2026-12-30) ────────────────────

def test_m1_la_upload_url_no_llega_al_log_si_el_put_falla(db, gloma, tiktok, s3, monkeypatch, caplog):
    import requests as rq

    caplog.set_level(logging.DEBUG)
    _conectar(db, gloma[1], gloma[0])
    original = tiktok.request

    def init_con_token(metodo, url, **kw):
        resp = original(metodo, url, **kw)
        if url.endswith("/video/init/"):
            resp._cuerpo["data"]["upload_url"] = "https://open-upload.tiktokapis.com/u/?upload_token=SECRETO-UPLOAD"
        return resp

    def put_caido(url, **kw):
        raise rq.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(svc.requests, "request", init_con_token)
    monkeypatch.setattr(svc.requests, "put", put_caido)
    assert _publicar(db, gloma[0]).status_code == 200
    pub = db.query(models.TikTokPublicacion).one()
    db.refresh(pub)
    assert pub.estado == "fallido"
    assert "SECRETO-UPLOAD" not in caplog.text
    assert "ConnectionError" in caplog.text


def test_b4_un_error_pasajero_al_consultar_no_marca_fallido(db, gloma, tiktok, s3, monkeypatch):
    _conectar(db, gloma[1], gloma[0])
    original = tiktok.request
    llamadas = {"status": 0}

    def con_429(metodo, url, **kw):
        if url.endswith("/status/fetch/"):
            llamadas["status"] += 1
            if llamadas["status"] == 1:
                return _Resp(429, {"error": {"code": "rate_limit_exceeded", "message": "", "log_id": "x"}})
        return original(metodo, url, **kw)

    monkeypatch.setattr(svc.requests, "request", con_429)
    assert _publicar(db, gloma[0]).status_code == 200
    pub = db.query(models.TikTokPublicacion).one()
    db.refresh(pub)
    assert pub.estado == "publicado"


def test_b4_mientras_hay_uno_en_curso_el_segundo_da_409(db, gloma, tiktok, s3, monkeypatch):
    _conectar(db, gloma[1], gloma[0])
    monkeypatch.setattr(svc, "lanzar", lambda fn, *a: None)  # el primero se queda «subiendo»
    assert _publicar(db, gloma[0]).status_code == 200
    assert _publicar(db, gloma[0]).status_code == 409
    assert sum(a["url"].endswith("/video/init/") for a in tiktok.api) == 1


def test_b4_si_la_validacion_falla_no_queda_la_reserva(db, gloma, tiktok, s3):
    _conectar(db, gloma[1], gloma[0])
    assert _publicar(db, gloma[0], privacy_level="PUBLIC_TO_EVERYONE").status_code == 400
    assert db.query(models.TikTokPublicacion).count() == 0
    assert _publicar(db, gloma[0]).status_code == 200  # no quedó bloqueado


def test_b5_una_subida_colgada_de_hace_mas_de_una_hora_no_bloquea(db, gloma, tiktok, s3):
    _conectar(db, gloma[1], gloma[0])
    db.add(models.TikTokPublicacion(
        team_id=gloma[1].id, modo="directo", s3_key="tiktok/x", video_size=1, estado="subiendo",
        created_at=datetime.utcnow() - timedelta(hours=2),
    ))
    db.commit()
    assert _publicar(db, gloma[0]).status_code == 200
    estados = sorted(p.estado for p in db.query(models.TikTokPublicacion).all())
    assert estados == ["fallido", "publicado"]


def test_n1_reconectar_la_misma_cuenta_no_revoca(db, gloma, tiktok):
    _conectar(db, gloma[1], gloma[0])
    tiktok.siguiente_token = _tokens(access="act.NUEVO", refresh="rft.NUEVO")
    resp = _cliente(db, gloma[0]).post("/tiktok/callback", json={"code": "c", "state": _state(db, gloma[0])})
    assert resp.status_code == 200
    assert tiktok.revocados == []


def test_b3_conectar_otra_cuenta_revoca_la_anterior(db, gloma, tiktok):
    _conectar(db, gloma[1], gloma[0])
    tiktok.siguiente_token = {**_tokens(access="act.NUEVO", refresh="rft.NUEVO"), "open_id": "open-OTRA"}
    resp = _cliente(db, gloma[0]).post("/tiktok/callback", json={"code": "c", "state": _state(db, gloma[0])})
    assert resp.status_code == 200
    assert tiktok.revocados == [ACCESS]
    assert db.query(models.TikTokConexion).one().open_id == "open-OTRA"


def test_n2_rol_owner_sin_ser_dueno_del_team_no_publica(db, gloma, tiktok, s3):
    _conectar(db, gloma[1], gloma[0])
    falso, _ = _cuenta(db, "rol.mal@test.com", "4", rol="owner", team=gloma[1])
    assert _cliente(db, falso).get("/tiktok/connect").status_code == 403
    assert _cliente(db, falso).get("/tiktok/access").json()["puede_publicar"] is False


def test_b2_respuesta_sin_refresh_token_no_conecta(db, gloma, tiktok):
    tiktok.siguiente_token = {k: v for k, v in _tokens().items() if k != "refresh_token"}
    resp = _cliente(db, gloma[0]).post("/tiktok/callback", json={"code": "c", "state": _state(db, gloma[0])})
    assert resp.status_code == 400
    assert db.query(models.TikTokConexion).count() == 0
