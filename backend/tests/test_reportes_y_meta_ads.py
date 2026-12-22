"""Reporte semanal de conversaciones y métricas de anuncios de Meta.

Lo que se protege:
  - La cola: encolar es idempotente, solo encola solo los lunes y el tick deja
    los reportes `listo` con los números correctos.
  - El aislamiento: un reporte de otra cuenta da 404, y una asesora no ve el
    módulo.
  - Meta: que solo la cuenta de Gloma entre, que el token no salga por ningún
    lado y que el upsert no duplique filas cuando el cron repasa un día.

Meta va mockeado: no hace falta red ni credenciales.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import crud, models, schemas
from app.routers import meta_ads as r_meta
from app.routers import reportes_semanales as r_rep
from app.services import meta_ads, reporte_conversaciones as svc

GLOMA = "gloma@glomabeauty.com"
OTRA = "otra.cuenta@test.com"
LUNES = date(2026, 12, 7)


@pytest.fixture(autouse=True)
def _frenos_limpios():
    """El freno en memoria del router se comparte entre tests (auditoría N12)."""
    r_meta._ultimo_intento.clear()
    yield
    r_meta._ultimo_intento.clear()


@pytest.fixture
def db():
    from app.database import Base

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    sesion = sessionmaker(bind=engine)()
    yield sesion
    sesion.close()
    engine.dispose()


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


def _utc(dia: date, hora_col: int, minuto: int = 0) -> datetime:
    """Hora de Colombia → UTC sin marcar, como se guarda en la base."""
    return datetime(dia.year, dia.month, dia.day, hora_col, minuto) + timedelta(hours=5)


def _chat(db, team, mensajes, *, nombre="Ana", wa="570000000001", creada=None, asignada="bot"):
    conv = models.Conversation(
        team_id=team.id, contact_wa_id=wa, contact_name=nombre, status="open",
        assigned_to=asignada, created_at=creada or mensajes[0][1],
        last_message_at=mensajes[-1][1],
    )
    db.add(conv)
    db.flush()
    for direccion, cuando, asesor in mensajes:
        db.add(models.Message(
            conversation_id=conv.id, direction=direccion, content="hola",
            created_at=cuando, sent_by_user_id=asesor,
        ))
    db.commit()
    return conv


# ---------------------------------------------------------------------------
# Semanas y cola
# ---------------------------------------------------------------------------

def test_semana_cerrada_es_la_ultima_completa_en_hora_colombia():
    # Lunes 14-dic 03:00 UTC = domingo 13-dic 22:00 en Colombia: la semana
    # cerrada todavía es la del 30-nov.
    assert svc.semana_cerrada(datetime(2026, 12, 14, 3, 0)) == date(2026, 11, 30)
    assert svc.semana_cerrada(datetime(2026, 12, 14, 6, 0)) == LUNES
    assert svc.rango_utc(LUNES) == (datetime(2026, 12, 7, 5), datetime(2026, 12, 14, 5))


def test_encolar_es_idempotente(db):
    _, team = _cuenta(db, GLOMA, "1")
    r1, creado1 = svc.encolar(db, team.id, LUNES)
    r2, creado2 = svc.encolar(db, team.id, LUNES)
    assert (creado1, creado2) == (True, False)
    assert r1.id == r2.id and r1.semana_fin == date(2026, 12, 13)
    with pytest.raises(ValueError):
        svc.encolar(db, team.id, date(2026, 12, 8))


def test_solo_encola_los_lunes_y_solo_cuentas_con_actividad(db):
    _, activa = _cuenta(db, GLOMA, "1")
    _cuenta(db, OTRA, "2")  # sin conversaciones esa semana
    _chat(db, activa, [("inbound", _utc(date(2026, 12, 9), 10), None)])

    assert svc.encolar_semana_cerrada(db, datetime(2026, 12, 13, 15)) == 0  # domingo
    assert svc.encolar_semana_cerrada(db, datetime(2026, 12, 14, 15)) == 1  # lunes
    assert svc.encolar_semana_cerrada(db, datetime(2026, 12, 14, 16)) == 0  # ya estaba
    filas = db.query(models.ReporteSemanalConversaciones).all()
    assert [(f.team_id, f.semana_inicio) for f in filas] == [(activa.id, LUNES)]


def test_tick_genera_el_reporte_con_los_numeros_de_la_semana(db):
    owner, team = _cuenta(db, GLOMA, "1")
    mie = date(2026, 12, 9)
    # Respondida por el bot a los 2 min y luego por la asesora.
    _chat(db, team, [
        ("inbound", _utc(mie, 10), None),
        ("outbound", _utc(mie, 10, 2), None),
        ("outbound", _utc(mie, 11), owner.id),
    ], asignada="Camila")
    # Quedó esperando: el último mensaje es del cliente.
    _chat(db, team, [
        ("inbound", _utc(mie, 15), None),
        ("outbound", _utc(mie, 15, 10), None),
        ("inbound", _utc(mie, 16), None),
    ], nombre=None, wa="570000008877")
    # Fuera de la semana: no cuenta.
    _chat(db, team, [("inbound", _utc(date(2026, 12, 14), 10), None)], wa="570000000002")

    svc.encolar(db, team.id, LUNES)
    db.commit()
    res = svc.tick(db, datetime(2026, 12, 15, 12))  # martes: no encola más
    assert res == {"encolados": 0, "listos": 1, "fallidos": 0, "pendientes": 0}

    rep = db.query(models.ReporteSemanalConversaciones).one()
    d = rep.datos
    assert rep.estado == models.REPORTE_LISTO
    assert d["conversaciones_activas"] == 2
    assert d["conversaciones_nuevas"] == 2
    assert d["mensajes_entrantes"] == 3
    assert d["mensajes_bot"] == 2
    assert d["mensajes_asesor"] == 1
    assert d["conversaciones_con_asesor"] == 1
    assert d["conversaciones_sin_responder"] == 1
    assert d["primera_respuesta_mediana_min"] == 6.0  # mediana de 2 y 10
    assert d["pendientes"][0]["contacto"] == "…8877"  # sin nombre: teléfono enmascarado
    assert d["por_dia"][2] == {"fecha": "2026-12-09", "nuevas": 2, "entrantes": 3, "salientes": 3}
    assert d["hora_pico"] in (10, 15, 16)
    # Lo que alimenta los gráficos
    assert [e["valor"] for e in d["embudo"]] == [2, 2, 1, 0]
    assert {x["rango"]: x["conversaciones"] for x in d["distribucion_respuesta"]} == {
        "< 1 min": 0, "1–5 min": 1, "5–30 min": 1, "30 min–2 h": 0, "> 2 h": 0, "Sin respuesta": 0,
    }
    assert d["mapa_calor"][2][10] == 1 and d["mapa_calor"][2][15] == 1 and d["mapa_calor"][2][16] == 1
    assert sum(map(sum, d["mapa_calor"])) == 3
    assert len(d["tendencia"]) == 8 and d["tendencia"][-1]["semana"] == "2026-12-07"
    assert d["tendencia"][-1]["conversaciones_activas"] == 2
    assert d["alertas"][0]["tono"] == "malo" and "1 sin responder" in d["alertas"][0]["texto"]
    assert len(d["alertas"]) <= 3


def test_las_alertas_ponen_primero_lo_malo_y_son_maximo_tres():
    pend = [{"horas_esperando": 30.0}, {"horas_esperando": 5.5}]
    out = svc.alertas(activas=40, anterior=60, sin_responder=pend, pct_5min=95,
                      ventas=2, ventas_cop=1_500_000, abandonadas=12)
    assert [a["tono"] for a in out] == ["malo", "malo", "malo"]
    assert out[0]["texto"] == "2 sin responder al cierre; la más antigua lleva 30 h"
    out = svc.alertas(activas=80, anterior=60, sin_responder=[], pct_5min=95,
                      ventas=1, ventas_cop=950_000, abandonadas=0)
    assert [a["texto"] for a in out] == [
        "Las conversaciones subieron 33% frente a la semana anterior",
        "El 95% recibió respuesta en menos de 5 min",
        "1 venta por $950.000",
    ]


def test_un_reporte_que_falla_se_reintenta_y_luego_queda_en_error(db, monkeypatch):
    _, team = _cuenta(db, GLOMA, "1")
    svc.encolar(db, team.id, LUNES)
    db.commit()

    def revienta(*a, **k):
        raise RuntimeError("detalle interno")

    monkeypatch.setattr(svc, "generar", revienta)
    for _ in range(svc.MAX_INTENTOS):
        svc.procesar_pendientes(db, datetime(2026, 12, 15))
    rep = db.query(models.ReporteSemanalConversaciones).one()
    assert rep.estado == models.REPORTE_ERROR
    assert rep.error == "No se pudo generar el reporte"  # sin el detalle interno


# ---------------------------------------------------------------------------
# Router de reportes: quién ve qué
# ---------------------------------------------------------------------------

def test_por_ahora_solo_gloma_ve_reportes(db, monkeypatch):
    """Decisión del CEO (22-dic): en producción solo la cuenta de Gloma."""
    monkeypatch.delenv("REPORTES_SEMANALES_PARA_TODOS", raising=False)
    gloma, _ = _cuenta(db, GLOMA, "1")
    otra, team_otra = _cuenta(db, OTRA, "2")
    svc.encolar(db, team_otra.id, LUNES)
    db.commit()
    assert r_rep.check_access(user=gloma, db=db).allowed is True
    assert r_rep.check_access(user=otra, db=db).allowed is False
    with pytest.raises(HTTPException) as exc:
        r_rep.listar(team_id=None, user=otra, db=db)
    assert exc.value.status_code == 403


def test_cada_cuenta_ve_solo_sus_reportes(db, monkeypatch):
    monkeypatch.setenv("REPORTES_SEMANALES_PARA_TODOS", "1")
    _, mia = _cuenta(db, "propia@test.com", "1")
    _, ajena = _cuenta(db, OTRA, "2")
    yo = db.query(models.User).filter_by(correo="propia@test.com").one()
    propio, _ = svc.encolar(db, mia.id, LUNES)
    ajeno, _ = svc.encolar(db, ajena.id, LUNES)
    db.commit()

    assert [c.team_id for c in r_rep.listar_cuentas(user=yo, db=db)] == [mia.id]
    assert [r.id for r in r_rep.listar(team_id=None, user=yo, db=db)] == [propio.id]
    assert r_rep.detalle(propio.id, user=yo, db=db).estado == "pendiente"
    for llamada in (
        lambda: r_rep.detalle(ajeno.id, user=yo, db=db),
        lambda: r_rep.listar(team_id=ajena.id, user=yo, db=db),
    ):
        with pytest.raises(HTTPException) as exc:
            llamada()
        assert exc.value.status_code == 404


def test_gloma_ve_tambien_las_cuentas_que_supervisa(db, monkeypatch):
    monkeypatch.setenv("SUPERVISION_CUENTAS", "viajes@test.com,sin.reportes@test.com")
    gloma, team_gloma = _cuenta(db, GLOMA, "1")
    _, viajes = _cuenta(db, "viajes@test.com", "2")
    _cuenta(db, "sin.reportes@test.com", "4")  # supervisada sin reportes: no se ofrece
    _, ajena = _cuenta(db, OTRA, "3")
    manual = models.ReporteSemanalConversaciones(
        team_id=viajes.id, semana_inicio=date(2026, 10, 19), semana_fin=date(2026, 10, 24),
        estado="listo", origen="manual", titulo="Conversaciones 19-24 oct", html="<h1>hola</h1>",
    )
    ajeno, _ = svc.encolar(db, ajena.id, LUNES)
    db.add(manual)
    db.commit()

    cuentas = r_rep.listar_cuentas(user=gloma, db=db)
    assert [(c.team_id, c.propia) for c in cuentas] == [(team_gloma.id, True), (viajes.id, False)]
    lista = r_rep.listar(team_id=viajes.id, user=gloma, db=db)
    assert [(r.titulo, r.origen) for r in lista] == [("Conversaciones 19-24 oct", "manual")]
    assert r_rep.detalle(manual.id, user=gloma, db=db).html == "<h1>hola</h1>"
    with pytest.raises(HTTPException) as exc:
        r_rep.detalle(ajeno.id, user=gloma, db=db)
    assert exc.value.status_code == 404


def test_los_manuales_no_chocan_con_la_semana_automatica(db):
    _, team = _cuenta(db, GLOMA, "1")
    auto, _ = svc.encolar(db, team.id, LUNES)
    for titulo in ("A", "B"):
        db.add(models.ReporteSemanalConversaciones(
            team_id=team.id, semana_inicio=LUNES, semana_fin=LUNES + timedelta(days=2),
            estado="listo", origen="manual", titulo=titulo, html="<p></p>",
        ))
    db.commit()
    otra, creado = svc.encolar(db, team.id, LUNES)
    assert creado is False and otra.id == auto.id


def test_la_asesora_no_ve_los_reportes(db, monkeypatch):
    monkeypatch.setenv("REPORTES_SEMANALES_PARA_TODOS", "1")
    _, team = _cuenta(db, "propia@test.com", "1")
    asesora, _ = _cuenta(db, "asesora@test.com", "3", rol="agent", team=team)
    assert r_rep.check_access(user=asesora, db=db).allowed is False
    with pytest.raises(HTTPException) as exc:
        r_rep.listar(team_id=None, user=asesora, db=db)
    assert exc.value.status_code == 403


# ---------------------------------------------------------------------------
# Meta Ads
# ---------------------------------------------------------------------------

FILA_META = {
    "date_start": "2026-12-19", "date_stop": "2026-12-19",
    "campaign_id": "111", "campaign_name": "Diciembre",
    "adset_id": "222", "adset_name": "Medellín 25-45",
    "ad_id": "333", "ad_name": "Video Coveñas",
    "impressions": "1000", "reach": "800", "clicks": "50",
    "inline_link_clicks": "40", "spend": "25000.50",
    "actions": [
        {"action_type": "link_click", "value": "40"},
        {"action_type": meta_ads.ACCION_CONVERSACION, "value": "10"},
    ],
}


@pytest.fixture
def conexion(db, monkeypatch):
    # La clave Fernet la pone `conftest.py`.
    owner, team = _cuenta(db, GLOMA, "1")
    monkeypatch.setattr(meta_ads, "validar_cuenta",
                        lambda *a, **k: meta_ads.InfoCuenta("Gloma Ads", "COP"))
    monkeypatch.setattr(meta_ads, "tiene_permiso_escritura", lambda *a, **k: True)
    c = meta_ads.guardar_conexion(
        db, team_id=team.id, ad_account_id="act_123456789",
        token="EAA" + "t" * 40, user_id=owner.id,
    )
    return owner, team, c


def test_el_token_se_guarda_cifrado_y_no_sale(db, conexion):
    owner, _, c = conexion
    assert c.ad_account_id == "123456789"
    assert "EAA" not in c.encrypted_access_token
    assert "REDACTED" in repr(c) and "EAA" not in repr(c)
    salida = r_meta.ver_conexion(user=owner, db=db).model_dump()
    assert not any("token" in k for k in salida)
    assert "EAA" not in str(salida)
    assert "EAA" not in repr(r_meta.ConexionIn(ad_account_id="123456", access_token="EAA" + "t" * 40))


def test_el_upsert_no_duplica_cuando_el_cron_repasa_el_dia(db, conexion):
    _, _, c = conexion
    meta_ads.guardar_insights(db, c, [FILA_META])
    db.commit()
    meta_ads.guardar_insights(db, c, [{**FILA_META, "spend": "30000", "impressions": "1200"}])
    db.commit()
    filas = db.query(models.MetaAdsMetricaDiaria).all()
    assert len(filas) == 1
    assert filas[0].gasto == Decimal("30000.00") and filas[0].impresiones == 1200
    assert filas[0].conversaciones == 10


def test_el_reporte_agrupa_por_campana_y_calcula_costos(db, conexion):
    owner, _, c = conexion
    meta_ads.guardar_insights(db, c, [
        FILA_META,
        {**FILA_META, "ad_id": "334", "ad_name": "Carrusel", "spend": "5000",
         "impressions": "1000", "clicks": "10", "actions": []},
        {**FILA_META, "date_start": "2026-12-18"},
    ])
    db.commit()
    rep = r_meta.reporte(fecha=None, user=owner, db=db)
    assert rep.fecha == date(2026, 12, 19)  # el más reciente con datos
    assert rep.moneda == "COP"
    assert len(rep.campanas) == 1 and len(rep.campanas[0].anuncios) == 2
    assert rep.totales.gasto == 30000.5
    assert rep.totales.conversaciones == 10
    assert rep.totales.costo_por_conversacion == 3000.05
    assert rep.totales.ctr == 3.0
    assert [d.fecha for d in rep.tendencia] == [date(2026, 12, 18), date(2026, 12, 19)]


def test_solo_la_cuenta_de_gloma_ve_meta_ads(db, conexion):
    owner, _, _ = conexion
    otra, _ = _cuenta(db, OTRA, "2")
    assert r_meta.check_access(user=owner, db=db).allowed is True
    assert r_meta.check_access(user=otra, db=db).allowed is False


def test_un_error_de_meta_no_frena_el_tick_y_queda_generico(db, conexion, monkeypatch):
    _, _, c = conexion

    def rechaza(*a, **k):
        raise meta_ads.MetaAdsError("Meta rechazó las credenciales o el id de la cuenta")

    monkeypatch.setattr(meta_ads, "pedir_insights", rechaza)
    assert meta_ads.tick(db, datetime(2026, 12, 20, 12)) == {
        "conexiones_ok": 0, "conexiones_fallidas": 1, "filas": 0,
    }
    db.refresh(c)
    assert c.ultimo_error == "Meta rechazó las credenciales o el id de la cuenta"


def test_normaliza_el_id_de_la_cuenta():
    assert meta_ads.normalizar_ad_account_id("act_123456") == "123456"
    assert meta_ads.normalizar_ad_account_id(" 123456 ") == "123456"
    with pytest.raises(ValueError):
        meta_ads.normalizar_ad_account_id("act_12ab")


# ---------------------------------------------------------------------------
# Hallazgos de la auditoría de seguridad (2026-12-21)
# ---------------------------------------------------------------------------

def test_un_422_no_devuelve_el_token():
    """Hallazgo 1: un campo faltante hacía que el 422 trajera el body entero."""
    from fastapi import FastAPI
    from fastapi.exceptions import RequestValidationError
    from fastapi.testclient import TestClient
    from app.dependencies import get_db, require_gloma_account
    from app.errores import validacion_sin_eco

    # Una app propia con el router y el mismo manejador que registra `main`
    # (importar `app.main` conecta a la base real).
    app = FastAPI()
    app.include_router(r_meta.router)
    app.add_exception_handler(RequestValidationError, validacion_sin_eco)
    app.dependency_overrides[require_gloma_account] = lambda: None
    app.dependency_overrides[get_db] = lambda: None
    r = TestClient(app).put("/meta-ads/conexion", json={"acces_token": "EAA" + "s" * 40})
    assert r.status_code == 422
    assert "EAA" not in r.text
    assert r.json()["detail"][0]["loc"][-1] == "ad_account_id"


def test_meta_ads_usa_el_team_de_gloma_aunque_este_en_otro(db, conexion):
    """Hallazgo 2: con dos membresías, el rol y la conexión salen del team de
    Gloma, no del primero que aparezca."""
    _, team_gloma, c = conexion
    usuaria, _ = _cuenta(db, "doble@test.com", "9")              # owner de su propio team
    db.add(models.TeamMember(team_id=team_gloma.id, user_id=usuaria.id, role="agent"))
    db.commit()
    assert r_meta._team_id(db, usuaria) == team_gloma.id
    assert r_meta._es_owner(db, usuaria) is False                # en Gloma es asesora
    assert r_meta.ver_conexion(user=usuaria, db=db).ad_account_id == c.ad_account_id


def test_un_nombre_que_es_un_numero_tambien_se_enmascara(db):
    conv = models.Conversation(contact_wa_id="570000004321", contact_name="+57 000 000 4321")
    assert svc._contacto(conv) == "…4321"
    assert svc._contacto(models.Conversation(contact_wa_id="570000004321", contact_name="Ana")) == "Ana"


@pytest.mark.parametrize("codigo, esperado", [
    (200, "permiso ads_read"),
    (100, "no es una cuenta publicitaria"),
    (190, "venció"),
    (1, "rechazó las credenciales"),
])
def test_el_rechazo_de_meta_dice_la_causa(codigo, esperado):
    import httpx
    r = httpx.Response(403, json={"error": {"code": codigo, "message": "texto de Meta"}})
    assert esperado in meta_ads._mensaje_rechazo(r)


def _fila(ad, gasto, imp, clics, conv, alcance=None):
    return models.MetaAdsMetricaDiaria(
        ad_id=ad, ad_name=ad, campaign_id="c", campaign_name="Campaña",
        gasto=Decimal(gasto), impresiones=imp, clics=clics, conversaciones=conv,
        alcance=alcance if alcance is not None else imp,
    )


def test_las_recomendaciones_salen_de_los_numeros():
    filas = [
        _fila("barato", 100_000, 10_000, 200, 40),           # 2.500 por chat
        _fila("normal", 100_000, 10_000, 150, 15),           # 6.667
        _fila("sin_chats", 60_000, 6_000, 80, 0),            # gasta y no conversa
        _fila("caro", 90_000, 9_000, 120, 5),                # 18.000 por chat
        _fila("cansado", 50_000, 8_000, 120, 10, alcance=2_000),   # frecuencia 4
        _fila("aburrido", 40_000, 9_000, 30, 6),             # CTR 0,33 %
        _fila("chiquito", 5_000, 300, 1, 0),                 # sin señal: nada
    ]
    recos = {(r["ad_id"], r["accion"]) for r in meta_ads.recomendaciones(filas, max_items=20)}
    assert ("barato", "escalar") in recos
    assert ("sin_chats", "pausar") in recos
    assert ("caro", "pausar") in recos
    assert ("cansado", "renovar") in recos
    assert ("aburrido", "revisar") in recos
    assert not any(ad == "chiquito" for ad, _ in recos)
    assert not any(ad == "normal" for ad, _ in recos)
    primera = meta_ads.recomendaciones(filas)[0]
    assert primera["accion"] == "pausar" and primera["ad_id"] == "sin_chats"


def test_sin_gasto_no_hay_recomendaciones():
    assert meta_ads.recomendaciones([]) == []



# ---------------------------------------------------------------------------
# Acciones sobre los anuncios (revisión de diseño de seguridad 2026-12-22)
# ---------------------------------------------------------------------------
from app.services import meta_ads_acciones as acc  # noqa: E402


def _ctx(user, team_id, llave="llave-1"):
    return acc.Contexto(user=user, team_id=team_id, idempotency_key=llave, ip="1.2.3.4", user_agent="test")


def _arbol(db, c, *, ejemplo, presupuesto=50_000):
    ids = ("ejemplo-c", "ejemplo-s", "ejemplo-a") if ejemplo else ("111", "222", "333")
    db.add_all([
        models.MetaAdsObjeto(conexion_id=c.id, nivel="campaign", objeto_id=ids[0], nombre="Camp",
                             estado="ACTIVE", es_ejemplo=ejemplo),
        models.MetaAdsObjeto(conexion_id=c.id, nivel="adset", objeto_id=ids[1], padre_id=ids[0],
                             nombre="Conjunto", estado="ACTIVE", presupuesto_diario=presupuesto,
                             es_ejemplo=ejemplo),
        models.MetaAdsObjeto(conexion_id=c.id, nivel="ad", objeto_id=ids[2], padre_id=ids[1],
                             nombre="Anuncio", estado="ACTIVE", es_ejemplo=ejemplo),
    ])
    db.commit()
    return ids


@pytest.fixture
def sin_red(monkeypatch):
    """Cualquier llamada HTTP revienta: prueba que el camino simulado no sale."""
    def prohibido(*a, **k):
        raise AssertionError("no debía llamar a Meta")
    monkeypatch.setattr(acc.httpx, "post", prohibido)
    monkeypatch.setattr(meta_ads.httpx, "get", prohibido)


def test_ejemplo_se_simula_sin_tocar_meta_y_queda_en_bitacora(db, conexion, sin_red, monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    owner, team, c = conexion
    _, adset, ad = _arbol(db, c, ejemplo=True)
    fila = acc.cambiar_estado(db, c, _ctx(owner, team.id), "ad", ad, "PAUSED")
    assert fila.resultado == "simulado" and fila.despues["estado"] == "PAUSED"
    assert fila.antes["estado"] == "ACTIVE" and fila.user_correo == GLOMA and fila.ip == "1.2.3.4"
    f2 = acc.cambiar_presupuesto(db, c, _ctx(owner, team.id, "llave-2"), "adset", adset, 50_000, 60_000)
    assert f2.resultado == "simulado"
    assert db.query(models.MetaAdsObjeto).filter_by(objeto_id=adset).one().presupuesto_diario == 60_000


@pytest.mark.parametrize("entorno", ["production", "", "staging"])
def test_ejemplo_fuera_de_local_se_rechaza(db, conexion, sin_red, monkeypatch, entorno):
    monkeypatch.setenv("APP_ENV", entorno)
    owner, team, c = conexion
    _, _, ad = _arbol(db, c, ejemplo=True)
    with pytest.raises(acc.AccionError) as exc:
        acc.cambiar_estado(db, c, _ctx(owner, team.id), "ad", ad, "PAUSED")
    assert exc.value.status == 403


def test_misma_llave_no_repite_la_accion(db, conexion, sin_red, monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    owner, team, c = conexion
    _, adset, _ = _arbol(db, c, ejemplo=True)
    f1 = acc.cambiar_presupuesto(db, c, _ctx(owner, team.id), "adset", adset, 50_000, 60_000)
    f2 = acc.cambiar_presupuesto(db, c, _ctx(owner, team.id), "adset", adset, 50_000, 60_000)
    assert f1.id == f2.id
    assert db.query(models.MetaAdsAccion).count() == 1


def test_limites_de_presupuesto(db, conexion, sin_red, monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    owner, team, c = conexion
    _, adset, _ = _arbol(db, c, ejemplo=True, presupuesto=100_000)
    n = iter(range(100))

    def intento(actual, nuevo):
        return acc.cambiar_presupuesto(db, c, _ctx(owner, team.id, f"k{next(n)}"), "adset", adset, actual, nuevo)

    for actual, nuevo, codigo in [(100_000, 151_000, 422), (100_000, 49_000, 422), (90_000, 100_000, 409)]:
        with pytest.raises(acc.AccionError) as exc:
            intento(actual, nuevo)
        assert exc.value.status == codigo
    assert intento(100_000, 150_000).resultado == "simulado"
    with pytest.raises(acc.AccionError) as exc:   # 15 min entre subidas
        intento(150_000, 160_000)
    assert exc.value.status == 429
    assert intento(150_000, 120_000).resultado == "simulado"  # bajar no espera
    # Pasan los 15 min: el tope acumulado es 2× lo que tenía al empezar el día (100.000).
    def pasan_20_min():
        db.query(models.MetaAdsAccion).update({"creado_at": datetime.utcnow() - timedelta(minutes=20)})
        db.commit()
    pasan_20_min()
    assert intento(120_000, 180_000).resultado == "simulado"
    pasan_20_min()
    with pytest.raises(acc.AccionError) as exc:   # cada paso ≤ 50 %, pero ya serían 2,1×
        intento(180_000, 210_000)
    assert exc.value.status == 422 and exc.value.extra["maximo"] == 200_000
    monkeypatch.setenv("META_ADS_PRESUPUESTO_MAX_COP", "150000")
    with pytest.raises(acc.AccionError) as exc:
        intento(180_000, 190_000)
    assert "techo" in exc.value.mensaje


def test_moneda_sin_techo_o_desconocida_falla_cerrada(monkeypatch):
    monkeypatch.delenv("META_ADS_PRESUPUESTO_MAX_USD", raising=False)
    assert acc.offset("COP") == 1 and acc.offset("usd") == 100
    assert acc.techo_unidades_meta("COP") == 2_000_000
    with pytest.raises(acc.AccionError):
        acc.techo_unidades_meta("USD")
    monkeypatch.setenv("META_ADS_PRESUPUESTO_MAX_USD", "300")
    assert acc.techo_unidades_meta("USD") == 30_000   # centavos
    with pytest.raises(acc.AccionError):
        acc.offset("XYZ")


def test_archivar_arrastra_a_los_hijos_y_no_se_reactiva(db, conexion, sin_red, monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    owner, team, c = conexion
    camp, adset, ad = _arbol(db, c, ejemplo=True)
    acc.cambiar_estado(db, c, _ctx(owner, team.id), "campaign", camp, "ARCHIVED")
    estados = {o.objeto_id: o.estado for o in db.query(models.MetaAdsObjeto).all()}
    assert estados == {camp: "ARCHIVED", adset: "ARCHIVED", ad: "ARCHIVED"}
    with pytest.raises(acc.AccionError) as exc:
        acc.cambiar_estado(db, c, _ctx(owner, team.id, "otra"), "campaign", camp, "ACTIVE")
    assert exc.value.status == 409


def test_freno_de_30_por_hora(db, conexion, sin_red, monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    owner, team, c = conexion
    _, _, ad = _arbol(db, c, ejemplo=True)
    for i in range(acc.MAX_ACCIONES_HORA):
        db.add(models.MetaAdsAccion(conexion_id=c.id, ad_account_id="1", nivel="ad", objeto_id=ad,
                                    accion="pausar", resultado="simulado", idempotency_key=f"v{i}"))
    db.commit()
    with pytest.raises(acc.AccionError) as exc:
        acc.cambiar_estado(db, c, _ctx(owner, team.id), "ad", ad, "PAUSED")
    assert exc.value.status == 429


class _Resp:
    def __init__(self, status=200, data=None):
        self.status_code, self._d, self.text = status, data or {}, ""

    def json(self):
        return self._d


def test_real_exige_permiso_id_numerico_y_cuenta_propia(db, conexion, monkeypatch):
    owner, team, c = conexion
    _, _, ad = _arbol(db, c, ejemplo=False)
    c.permite_escritura = False
    db.commit()
    with pytest.raises(acc.AccionError) as exc:
        acc.cambiar_estado(db, c, _ctx(owner, team.id), "ad", ad, "PAUSED")
    assert exc.value.status == 403
    c.permite_escritura = True
    db.commit()
    # El objeto existe en la caché, pero Meta dice que es de OTRA cuenta.
    monkeypatch.setattr(meta_ads, "_get", lambda *a, **k: {"account_id": "999", "adset_id": "222", "status": "ACTIVE"})
    monkeypatch.setattr(acc.httpx, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no")))
    with pytest.raises(acc.AccionError) as exc:
        acc.cambiar_estado(db, c, _ctx(owner, team.id, "k2"), "ad", ad, "PAUSED")
    assert exc.value.status == 404


def test_real_escribe_relee_y_cierra_la_bitacora(db, conexion, monkeypatch):
    owner, team, c = conexion
    _, adset, _ = _arbol(db, c, ejemplo=False)
    estado = {"daily_budget": "50000"}

    def get(path, token, version, params):
        return {"account_id": c.ad_account_id, "campaign_id": "111", "status": "ACTIVE", "name": "Conjunto",
                "daily_budget": estado["daily_budget"]}

    def post(url, data, timeout, headers):
        assert headers["Authorization"].startswith("Bearer EAA") and "access_token" not in url
        estado["daily_budget"] = data["daily_budget"]
        return _Resp(200, {"success": True})

    monkeypatch.setattr(meta_ads, "_get", get)
    monkeypatch.setattr(acc.httpx, "post", post)
    fila = acc.cambiar_presupuesto(db, c, _ctx(owner, team.id), "adset", adset, 50_000, 70_000)
    assert fila.resultado == "ok" and fila.despues["presupuesto_diario"] == 70_000
    assert fila.antes["presupuesto_diario"] == 50_000


def test_real_sin_respuesta_queda_desconocido(db, conexion, monkeypatch):
    owner, team, c = conexion
    _, _, ad = _arbol(db, c, ejemplo=False)
    monkeypatch.setattr(meta_ads, "_get", lambda *a, **k: {"account_id": c.ad_account_id, "adset_id": "222",
                                                           "status": "ACTIVE"})

    def post(*a, **k):
        raise acc.httpx.ReadTimeout("lento")

    monkeypatch.setattr(acc.httpx, "post", post)
    fila = acc.cambiar_estado(db, c, _ctx(owner, team.id), "ad", ad, "PAUSED")
    assert fila.resultado == "desconocido" and "no respondió" in fila.error


def test_el_presupuesto_no_acepta_decimales_ni_texto():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        r_meta.PresupuestoIn(nivel="adset", objeto_id="1", presupuesto_actual=50000, presupuesto_nuevo=60000.5)
    with pytest.raises(ValidationError):
        r_meta.PresupuestoIn(nivel="adset", objeto_id="1", presupuesto_actual=50000, presupuesto_nuevo="60000")
    with pytest.raises(ValidationError):
        r_meta.PresupuestoIn(nivel="ad", objeto_id="1", presupuesto_actual=1, presupuesto_nuevo=2)


def test_cambiar_de_cuenta_borra_la_cache_de_objetos(db, conexion, monkeypatch):
    owner, team, c = conexion
    _arbol(db, c, ejemplo=False)
    meta_ads.guardar_conexion(db, team_id=team.id, ad_account_id="act_555555", token="EAA" + "u" * 40,
                              user_id=owner.id)
    assert db.query(models.MetaAdsObjeto).filter_by(conexion_id=c.id).count() == 0


def test_tick_sin_cuentas_termina_ok_y_lo_dice(db, caplog):
    import logging
    with caplog.at_level(logging.INFO):
        res = meta_ads.tick(db, datetime(2026, 12, 22, 7))
    assert res["mensaje"] == "sin cuentas publicitarias conectadas"
    assert "nada que actualizar (ok)" in caplog.text


def test_tick_sin_anuncios_termina_ok_y_lo_dice(db, conexion, monkeypatch, caplog):
    import logging
    monkeypatch.setattr(meta_ads, "pedir_insights", lambda *a, **k: [])
    monkeypatch.setattr(meta_ads, "sincronizar_estructura", lambda *a, **k: 0)
    with caplog.at_level(logging.INFO):
        res = meta_ads.tick(db, datetime(2026, 12, 22, 7))
    assert res == {"conexiones_ok": 1, "conexiones_fallidas": 0, "filas": 0,
                   "mensaje": "sin anuncios por actualizar"}
    assert "sin anuncios por actualizar" in caplog.text


def test_reintento_tras_error_y_llave_reutilizada(db, conexion, monkeypatch):
    """Auditoría N4: reintentar un pedido que falló repite el error (no «Listo»);
    una llave usada para otro cambio se rechaza."""
    owner, team, c = conexion
    _, _, ad = _arbol(db, c, ejemplo=False)
    monkeypatch.setattr(meta_ads, "_get", lambda *a, **k: {"account_id": c.ad_account_id, "adset_id": "222",
                                                           "status": "ACTIVE"})
    monkeypatch.setattr(acc.httpx, "post", lambda *a, **k: _Resp(400, {"error": {"code": 200}}))
    for _ in range(2):
        with pytest.raises(acc.AccionError) as exc:
            acc.cambiar_estado(db, c, _ctx(owner, team.id, "misma"), "ad", ad, "PAUSED")
        assert "ads_management" in exc.value.mensaje
    with pytest.raises(acc.AccionError) as exc:
        acc.cambiar_estado(db, c, _ctx(owner, team.id, "misma"), "ad", ad, "ARCHIVED")
    assert exc.value.status == 422
    assert db.query(models.MetaAdsAccion).count() == 1


def test_activar_respeta_el_techo_del_conjunto(db, conexion, sin_red, monkeypatch):
    """Auditoría N3: activar un anuncio cuyo conjunto quedó por encima del techo."""
    monkeypatch.setenv("APP_ENV", "development")
    owner, team, c = conexion
    _, adset, ad = _arbol(db, c, ejemplo=True, presupuesto=3_000_000)
    db.query(models.MetaAdsObjeto).filter_by(objeto_id=ad).update({"estado": "PAUSED"})
    db.commit()
    with pytest.raises(acc.AccionError) as exc:
        acc.cambiar_estado(db, c, _ctx(owner, team.id), "ad", ad, "ACTIVE")
    assert exc.value.status == 409 and "techo" in exc.value.mensaje


def test_un_error_de_red_cualquiera_queda_desconocido(db, conexion, monkeypatch):
    """Auditoría N2: no solo timeouts; nada queda `pendiente`."""
    owner, team, c = conexion
    _, _, ad = _arbol(db, c, ejemplo=False)
    monkeypatch.setattr(meta_ads, "_get", lambda *a, **k: {"account_id": c.ad_account_id, "adset_id": "222",
                                                           "status": "ACTIVE"})

    def post(*a, **k):
        raise acc.httpx.RemoteProtocolError("corte")

    monkeypatch.setattr(acc.httpx, "post", post)
    assert acc.cambiar_estado(db, c, _ctx(owner, team.id), "ad", ad, "PAUSED").resultado == "desconocido"
    assert db.query(models.MetaAdsAccion).filter_by(resultado="pendiente").count() == 0


def test_bloqueo_por_objeto_en_postgres():
    """Auditoría N1: el lock se toma y se suelta en la MISMA conexión, y un
    segundo intento simultáneo sobre el mismo objeto se rechaza (409) en vez de
    esperar. Corre contra Postgres (POSTGRES_TEST_URL); si no hay, se salta."""
    import os
    from sqlalchemy import create_engine, text as sql
    url = os.getenv("POSTGRES_TEST_URL")
    if not url:
        pytest.skip("sin POSTGRES_TEST_URL")
    motor = create_engine(url)
    sesion = sessionmaker(bind=motor)()
    llave = acc._llave_lock(999999, "objeto-prueba")
    try:
        with acc._Bloqueo(sesion, llave):
            sesion.commit()   # el commit de la Session ya no suelta ni mueve el lock
            with pytest.raises(acc.AccionError) as exc:
                with acc._Bloqueo(sessionmaker(bind=motor)(), llave):
                    pass
            assert exc.value.status == 409
        with motor.connect() as c:
            sueltos = c.execute(sql("SELECT count(*) FROM pg_locks WHERE locktype='advisory' "
                                    "AND objid = (:k & 4294967295)"), {"k": llave}).scalar()
        assert sueltos == 0
    finally:
        sesion.close()
        motor.dispose()


def test_activar_una_campana_revisa_sus_conjuntos(db, conexion, sin_red, monkeypatch):
    """Auditoría N3: la campaña no tiene presupuesto propio, pero su conjunto
    activo pasa del techo: activarla dispararía ese gasto."""
    monkeypatch.setenv("APP_ENV", "development")
    owner, team, c = conexion
    camp, _, _ = _arbol(db, c, ejemplo=True, presupuesto=3_000_000)
    db.query(models.MetaAdsObjeto).filter_by(objeto_id=camp).update({"estado": "PAUSED"})
    db.commit()
    with pytest.raises(acc.AccionError) as exc:
        acc.cambiar_estado(db, c, _ctx(owner, team.id), "campaign", camp, "ACTIVE")
    assert exc.value.status == 409 and "techo" in exc.value.mensaje
