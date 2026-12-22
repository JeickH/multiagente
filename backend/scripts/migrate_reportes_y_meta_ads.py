"""Migración idempotente: métricas de anuncios de Meta y reporte semanal.

Tablas nuevas (declaradas también en `models.py`, con los mismos DEFAULT, por
el gotcha de `create_all()` del 17-sep-2026):

  meta_ads_conexiones                 una cuenta publicitaria por team, token cifrado
  meta_ads_metricas_diarias           métricas por anuncio y día (upsert del cron)
  reportes_semanales_conversaciones   cola + resultado del reporte semanal; también
                                      guarda reportes manuales en HTML (`origen`)

Idempotente (`IF NOT EXISTS` en todo). Al final verifica columnas, DEFAULT y
restricciones, y sale con 1 si algo no cuadra.

Uso:
    # Local (el proyecto de compose se llama `wati`)
    docker compose -p wati exec -T backend python scripts/migrate_reportes_y_meta_ads.py

    # Producción (EC2 gloma-db, por la task-def viva)
    ./backend/scripts/rds_exec.sh backend/scripts/migrate_reportes_y_meta_ads.py

Paridad local ↔ producción: va en los dos entornos y con el despliegue de la
imagen — sin el `models.py` nuevo, el ORM no ve las tablas.
"""
from __future__ import annotations

import os
import sys

_RAIZ = (
    os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if "__file__" in globals()
    else "/app"
)
sys.path.insert(0, _RAIZ)

from sqlalchemy import text  # type: ignore

from app.database import SessionLocal  # type: ignore


DDL = [
    "SET lock_timeout = '10s'",
    """
    CREATE TABLE IF NOT EXISTS meta_ads_conexiones (
        id                        SERIAL PRIMARY KEY,
        team_id                   INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
        ad_account_id             VARCHAR(32) NOT NULL,
        nombre_cuenta             VARCHAR(255),
        moneda                    VARCHAR(8),
        encrypted_access_token    TEXT NOT NULL,
        api_version               VARCHAR(16) NOT NULL DEFAULT 'v22.0',
        activo                    BOOLEAN NOT NULL DEFAULT true,
        ultima_sincronizacion_at  TIMESTAMP,
        ultimo_error              VARCHAR(255),
        registrada_por_user_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
        created_at                TIMESTAMP NOT NULL DEFAULT now(),
        updated_at                TIMESTAMP NOT NULL DEFAULT now(),
        CONSTRAINT meta_ads_conexiones_team_id_key UNIQUE (team_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_meta_ads_conexiones_id ON meta_ads_conexiones (id)",
    """
    CREATE TABLE IF NOT EXISTS meta_ads_metricas_diarias (
        id              SERIAL PRIMARY KEY,
        conexion_id     INTEGER NOT NULL REFERENCES meta_ads_conexiones(id) ON DELETE CASCADE,
        fecha           DATE NOT NULL,
        campaign_id     VARCHAR(32) NOT NULL,
        campaign_name   VARCHAR(255),
        adset_id        VARCHAR(32),
        adset_name      VARCHAR(255),
        ad_id           VARCHAR(32) NOT NULL,
        ad_name         VARCHAR(255),
        impresiones     INTEGER NOT NULL DEFAULT 0,
        alcance         INTEGER NOT NULL DEFAULT 0,
        clics           INTEGER NOT NULL DEFAULT 0,
        clics_enlace    INTEGER NOT NULL DEFAULT 0,
        gasto           NUMERIC(14, 2) NOT NULL DEFAULT 0,
        conversaciones  INTEGER NOT NULL DEFAULT 0,
        acciones        JSONB NOT NULL DEFAULT '[]'::jsonb,
        actualizado_at  TIMESTAMP NOT NULL DEFAULT now(),
        CONSTRAINT uq_meta_ads_metrica_dia_ad UNIQUE (conexion_id, fecha, ad_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_meta_ads_metricas_diarias_id ON meta_ads_metricas_diarias (id)",
    # Acciones (22-dic): permiso de escritura, caché de objetos y bitácora.
    "ALTER TABLE meta_ads_conexiones ADD COLUMN IF NOT EXISTS permite_escritura BOOLEAN NOT NULL DEFAULT false",
    """
    CREATE TABLE IF NOT EXISTS meta_ads_objetos (
        id                  SERIAL PRIMARY KEY,
        conexion_id         INTEGER NOT NULL REFERENCES meta_ads_conexiones(id) ON DELETE CASCADE,
        nivel               VARCHAR(16) NOT NULL,
        objeto_id           VARCHAR(40) NOT NULL,
        padre_id            VARCHAR(40),
        nombre              VARCHAR(255),
        estado              VARCHAR(24),
        estado_efectivo     VARCHAR(40),
        presupuesto_diario  BIGINT,
        presupuesto_total   BIGINT,
        es_ejemplo          BOOLEAN NOT NULL DEFAULT false,
        actualizado_at      TIMESTAMP NOT NULL DEFAULT now(),
        CONSTRAINT uq_meta_ads_objeto UNIQUE (conexion_id, nivel, objeto_id),
        CONSTRAINT ck_meta_ads_objeto_nivel CHECK (nivel IN ('campaign', 'adset', 'ad'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_meta_ads_objetos_id ON meta_ads_objetos (id)",
    """
    CREATE TABLE IF NOT EXISTS meta_ads_acciones (
        id               SERIAL PRIMARY KEY,
        conexion_id      INTEGER REFERENCES meta_ads_conexiones(id) ON DELETE SET NULL,
        team_id          INTEGER REFERENCES teams(id) ON DELETE SET NULL,
        ad_account_id    VARCHAR(32) NOT NULL,
        user_id          INTEGER REFERENCES users(id) ON DELETE SET NULL,
        user_correo      VARCHAR(255),
        nivel            VARCHAR(16) NOT NULL,
        objeto_id        VARCHAR(40) NOT NULL,
        objeto_nombre    VARCHAR(255),
        accion           VARCHAR(24) NOT NULL,
        antes            JSONB,
        solicitado       JSONB,
        despues          JSONB,
        resultado        VARCHAR(16) NOT NULL DEFAULT 'pendiente',
        error            VARCHAR(255),
        idempotency_key  VARCHAR(64) NOT NULL,
        ip               VARCHAR(64),
        user_agent       VARCHAR(255),
        creado_at        TIMESTAMP NOT NULL DEFAULT now(),
        cerrado_at       TIMESTAMP,
        CONSTRAINT uq_meta_ads_accion_idem UNIQUE (conexion_id, idempotency_key),
        CONSTRAINT ck_meta_ads_accion_resultado
            CHECK (resultado IN ('pendiente', 'ok', 'error', 'desconocido', 'simulado'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_meta_ads_acciones_id ON meta_ads_acciones (id)",
    "CREATE INDEX IF NOT EXISTS ix_meta_ads_acciones_conexion_creado ON meta_ads_acciones (conexion_id, creado_at)",
    "CREATE INDEX IF NOT EXISTS ix_meta_ads_acciones_objeto ON meta_ads_acciones (conexion_id, objeto_id, creado_at)",
    # La bitácora no se borra y una fila cerrada no se reescribe. Lo único
    # permitido después de cerrar es que el FK pase a NULL (ON DELETE SET NULL
    # de la conexión o del usuario).
    """
    CREATE OR REPLACE FUNCTION meta_ads_acciones_inmutable() RETURNS trigger AS $$
    BEGIN
        IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'meta_ads_acciones es solo de anexar: no se borran filas';
        END IF;
        IF OLD.resultado <> 'pendiente' THEN
            IF (NEW.conexion_id IS NULL OR NEW.conexion_id = OLD.conexion_id)
               AND (NEW.user_id IS NULL OR NEW.user_id = OLD.user_id)
               AND (NEW.team_id IS NULL OR NEW.team_id = OLD.team_id)
               AND NEW.resultado = OLD.resultado AND NEW.antes IS NOT DISTINCT FROM OLD.antes
               AND NEW.despues IS NOT DISTINCT FROM OLD.despues
               AND NEW.solicitado IS NOT DISTINCT FROM OLD.solicitado
               AND NEW.error IS NOT DISTINCT FROM OLD.error
               AND NEW.cerrado_at IS NOT DISTINCT FROM OLD.cerrado_at THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'meta_ads_acciones: una acción cerrada no se modifica';
        END IF;
        RETURN NEW;
    END $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS tg_meta_ads_acciones_inmutable ON meta_ads_acciones",
    """
    CREATE TRIGGER tg_meta_ads_acciones_inmutable
        BEFORE UPDATE OR DELETE ON meta_ads_acciones
        FOR EACH ROW EXECUTE FUNCTION meta_ads_acciones_inmutable()
    """,
    """
    CREATE OR REPLACE FUNCTION meta_ads_acciones_sin_truncate() RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION 'meta_ads_acciones es solo de anexar: no se vacía';
    END $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS tg_meta_ads_acciones_sin_truncate ON meta_ads_acciones",
    """
    CREATE TRIGGER tg_meta_ads_acciones_sin_truncate
        BEFORE TRUNCATE ON meta_ads_acciones
        FOR EACH STATEMENT EXECUTE FUNCTION meta_ads_acciones_sin_truncate()
    """,
    "CREATE INDEX IF NOT EXISTS ix_meta_ads_metricas_conexion_fecha ON meta_ads_metricas_diarias (conexion_id, fecha)",
    """
    CREATE TABLE IF NOT EXISTS reportes_semanales_conversaciones (
        id             SERIAL PRIMARY KEY,
        team_id        INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
        semana_inicio  DATE NOT NULL,
        semana_fin     DATE NOT NULL,
        estado         VARCHAR(16) NOT NULL DEFAULT 'pendiente',
        intentos       INTEGER NOT NULL DEFAULT 0,
        datos          JSONB,
        error          VARCHAR(255),
        creado_at      TIMESTAMP NOT NULL DEFAULT now(),
        generado_at    TIMESTAMP,
        origen         VARCHAR(16) NOT NULL DEFAULT 'automatico',
        titulo         VARCHAR(200),
        html           TEXT,
        CONSTRAINT ck_reporte_semanal_estado CHECK (estado IN ('pendiente', 'listo', 'error'))
    )
    """,
    # Segunda versión de la tabla (21-dic): reportes manuales en HTML. Si la
    # tabla ya existía de la primera corrida, se le agregan las columnas y la
    # UNIQUE de semana pasa a ser parcial (solo los automáticos).
    "ALTER TABLE reportes_semanales_conversaciones ADD COLUMN IF NOT EXISTS origen VARCHAR(16) NOT NULL DEFAULT 'automatico'",
    "ALTER TABLE reportes_semanales_conversaciones ADD COLUMN IF NOT EXISTS titulo VARCHAR(200)",
    "ALTER TABLE reportes_semanales_conversaciones ADD COLUMN IF NOT EXISTS html TEXT",
    "ALTER TABLE reportes_semanales_conversaciones DROP CONSTRAINT IF EXISTS uq_reporte_semanal_team_semana",
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_reporte_semanal_team_semana
        ON reportes_semanales_conversaciones (team_id, semana_inicio)
        WHERE origen = 'automatico'
    """,
    """
    DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_reporte_semanal_origen') THEN
            ALTER TABLE reportes_semanales_conversaciones
                ADD CONSTRAINT ck_reporte_semanal_origen CHECK (origen IN ('automatico', 'manual'));
        END IF;
    END $$
    """,
    "CREATE INDEX IF NOT EXISTS ix_reportes_semanales_conversaciones_id ON reportes_semanales_conversaciones (id)",
    "CREATE INDEX IF NOT EXISTS ix_reportes_semanales_estado ON reportes_semanales_conversaciones (estado)",
]

# (tabla, columna) → fragmento que debe aparecer en el DEFAULT real.
DEFAULTS = {
    ("meta_ads_conexiones", "api_version"): "v22.0",
    ("meta_ads_conexiones", "activo"): "true",
    ("meta_ads_conexiones", "created_at"): "now()",
    ("meta_ads_conexiones", "updated_at"): "now()",
    ("meta_ads_metricas_diarias", "impresiones"): "0",
    ("meta_ads_metricas_diarias", "gasto"): "0",
    ("meta_ads_metricas_diarias", "conversaciones"): "0",
    ("meta_ads_metricas_diarias", "acciones"): "[]",
    ("meta_ads_metricas_diarias", "actualizado_at"): "now()",
    ("reportes_semanales_conversaciones", "estado"): "pendiente",
    ("reportes_semanales_conversaciones", "intentos"): "0",
    ("reportes_semanales_conversaciones", "creado_at"): "now()",
    ("reportes_semanales_conversaciones", "origen"): "automatico",
    ("meta_ads_conexiones", "permite_escritura"): "false",
    ("meta_ads_objetos", "es_ejemplo"): "false",
    ("meta_ads_acciones", "resultado"): "pendiente",
}

CONSTRAINTS = [
    "meta_ads_conexiones_team_id_key",
    "uq_meta_ads_metrica_dia_ad",
    "ck_reporte_semanal_estado",
    "ck_reporte_semanal_origen",
    "uq_meta_ads_objeto",
    "ck_meta_ads_objeto_nivel",
    "uq_meta_ads_accion_idem",
    "ck_meta_ads_accion_resultado",
]


def main() -> int:
    db = SessionLocal()
    try:
        for sentencia in DDL:
            db.execute(text(sentencia))
        db.commit()

        reparados = 0
        for (tabla, col), esperado in DEFAULTS.items():
            real = db.execute(
                text(
                    "SELECT column_default FROM information_schema.columns "
                    "WHERE table_name = :t AND column_name = :c"
                ),
                {"t": tabla, "c": col},
            ).scalar()
            if real is None or esperado not in real:
                # La tabla la creó `create_all()` sin el DEFAULT: se repone.
                valor = {"now()": "now()", "[]": "'[]'::jsonb", "true": "true", "false": "false"}.get(
                    esperado, f"'{esperado}'" if not esperado.isdigit() else esperado
                )
                db.execute(text(f"ALTER TABLE {tabla} ALTER COLUMN {col} SET DEFAULT {valor}"))
                reparados += 1
        db.commit()

        faltan = []
        for nombre in CONSTRAINTS:
            existe = db.execute(
                text("SELECT 1 FROM pg_constraint WHERE conname = :n"), {"n": nombre}
            ).scalar()
            if not existe:
                faltan.append(nombre)

        parcial = db.execute(text(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_reporte_semanal_team_semana'"
        )).scalar() or ""
        if "UNIQUE" not in parcial or "automatico" not in parcial:
            faltan.append("uq_reporte_semanal_team_semana (UNIQUE parcial)")

        if not db.execute(text(
            "SELECT 1 FROM pg_trigger WHERE tgname = 'tg_meta_ads_acciones_inmutable'"
        )).scalar():
            faltan.append("tg_meta_ads_acciones_inmutable (trigger)")

        for tabla in ("meta_ads_conexiones", "meta_ads_metricas_diarias", "meta_ads_objetos",
                      "meta_ads_acciones", "reportes_semanales_conversaciones"):
            n = db.execute(text(f"SELECT COUNT(*) FROM {tabla}")).scalar()
            print(f"OK: {tabla} ({n} fila(s))")
        print(f"DEFAULT reparados: {reparados}")
        if faltan:
            print("FALTAN restricciones: " + ", ".join(faltan))
            return 1
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
