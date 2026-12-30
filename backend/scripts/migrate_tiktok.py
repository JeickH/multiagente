"""Migración idempotente: publicación en TikTok desde la cuenta de Gloma.

Tablas nuevas (declaradas también en `models.py`, con los mismos DEFAULT, por
el gotcha de `create_all()` del 17-sep-2026):

  tiktok_conexiones      una cuenta de TikTok por team, tokens cifrados (Fernet)
  tiktok_oauth_states    `state` del OAuth: SHA-256, un solo uso, con vencimiento
  tiktok_publicaciones   cada video mandado a TikTok y en qué va

Idempotente (`IF NOT EXISTS` en todo). Al final verifica DEFAULT y
restricciones —y repone los DEFAULT si `create_all()` creó la tabla antes— y
sale con 1 si algo no cuadra.

Uso:
    # Local (el proyecto de compose se llama `wati`)
    docker compose -p wati exec -T backend python scripts/migrate_tiktok.py

    # Producción (EC2 gloma-db, por la task-def viva)
    ./backend/scripts/rds_exec.sh backend/scripts/migrate_tiktok.py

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
    CREATE TABLE IF NOT EXISTS tiktok_conexiones (
        id                       SERIAL PRIMARY KEY,
        team_id                  INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
        open_id                  VARCHAR(128) NOT NULL,
        display_name             VARCHAR(255),
        avatar_url               TEXT,
        scope                    VARCHAR(255),
        encrypted_access_token   TEXT NOT NULL,
        encrypted_refresh_token  TEXT NOT NULL,
        access_expires_at        TIMESTAMP NOT NULL,
        refresh_expires_at       TIMESTAMP NOT NULL,
        conectada_por_user_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
        created_at               TIMESTAMP NOT NULL DEFAULT now(),
        updated_at               TIMESTAMP NOT NULL DEFAULT now(),
        CONSTRAINT tiktok_conexiones_team_id_key UNIQUE (team_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_tiktok_conexiones_id ON tiktok_conexiones (id)",
    """
    CREATE TABLE IF NOT EXISTS tiktok_oauth_states (
        id          SERIAL PRIMARY KEY,
        state_hash  VARCHAR(64) NOT NULL,
        user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        team_id     INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
        expires_at  TIMESTAMP NOT NULL,
        used_at     TIMESTAMP,
        created_at  TIMESTAMP NOT NULL DEFAULT now(),
        CONSTRAINT tiktok_oauth_states_state_hash_key UNIQUE (state_hash)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_tiktok_oauth_states_id ON tiktok_oauth_states (id)",
    """
    CREATE TABLE IF NOT EXISTS tiktok_publicaciones (
        id             SERIAL PRIMARY KEY,
        team_id        INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
        user_id        INTEGER REFERENCES users(id) ON DELETE SET NULL,
        modo           VARCHAR(16) NOT NULL DEFAULT 'directo',
        s3_key         VARCHAR(255) NOT NULL,
        video_size     BIGINT NOT NULL,
        titulo         TEXT,
        privacy_level  VARCHAR(32),
        opciones       JSONB,
        publish_id     VARCHAR(64),
        estado         VARCHAR(16) NOT NULL DEFAULT 'subiendo',
        error          VARCHAR(255),
        fail_reason    VARCHAR(64),
        post_id        VARCHAR(64),
        created_at     TIMESTAMP NOT NULL DEFAULT now(),
        updated_at     TIMESTAMP NOT NULL DEFAULT now(),
        CONSTRAINT ck_tiktok_publicacion_estado
            CHECK (estado IN ('subiendo', 'procesando', 'publicado', 'en_borradores', 'fallido')),
        CONSTRAINT ck_tiktok_publicacion_modo CHECK (modo IN ('directo', 'borrador'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_tiktok_publicaciones_id ON tiktok_publicaciones (id)",
    "CREATE INDEX IF NOT EXISTS ix_tiktok_publicaciones_team_creado ON tiktok_publicaciones (team_id, created_at)",
]

# (tabla, columna) → fragmento que debe aparecer en el DEFAULT real.
DEFAULTS = {
    ("tiktok_conexiones", "created_at"): "now()",
    ("tiktok_conexiones", "updated_at"): "now()",
    ("tiktok_oauth_states", "created_at"): "now()",
    ("tiktok_publicaciones", "modo"): "directo",
    ("tiktok_publicaciones", "estado"): "subiendo",
    ("tiktok_publicaciones", "created_at"): "now()",
    ("tiktok_publicaciones", "updated_at"): "now()",
}

CONSTRAINTS = [
    "tiktok_conexiones_team_id_key",
    "tiktok_oauth_states_state_hash_key",
    "ck_tiktok_publicacion_estado",
    "ck_tiktok_publicacion_modo",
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
                valor = "now()" if esperado == "now()" else f"'{esperado}'"
                db.execute(text(f"ALTER TABLE {tabla} ALTER COLUMN {col} SET DEFAULT {valor}"))
                reparados += 1
        db.commit()

        faltan = [
            nombre for nombre in CONSTRAINTS
            if not db.execute(
                text("SELECT 1 FROM pg_constraint WHERE conname = :n"), {"n": nombre}
            ).scalar()
        ]
        for tabla in ("tiktok_conexiones", "tiktok_oauth_states", "tiktok_publicaciones"):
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
