"""Manejadores de error globales de la API."""
from __future__ import annotations

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


async def validacion_sin_eco(_: Request, exc: RequestValidationError) -> JSONResponse:
    """El 422 por defecto devuelve en `input` lo que llegó, y en un error
    `missing` ese `input` es el body ENTERO: un PUT de credenciales con un campo
    mal escrito le devolvía el token al navegador (auditoría de seguridad
    2026-12-21). Aquí sale solo dónde y qué falló, nunca el valor."""
    errores = [
        {"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")}
        for e in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errores})
