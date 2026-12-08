"""Catálogo reutilizable de respuestas de error HTTP para la documentación OpenAPI de FastAPI.

Contexto del módulo:
    Centraliza el esquema estándar de errores de la API (`ErrorResponse`) y la utilidad
    `respuestas_error` para declarar de forma explícita en cada operación (`GET`, `POST`,
    `PATCH`, `DELETE`) los códigos de fallo que FastAPI puede devolver y su significado en
    Swagger UI (`/docs`) y ReDoc (`/redoc`).

Clases y utilidades principales:
    - `ErrorResponse`: Modelo Pydantic que representa el cuerpo JSON `{"detail": "..."}`
      emitido por `HTTPException`.
    - `respuestas_error`: Construye el diccionario compatible con el parámetro `responses`
      de los decoradores de ruta de FastAPI.
"""

from typing import Any, Dict, Mapping, Optional, Union
from pydantic import BaseModel, Field


class ErrorResponse(BaseModel):
    """Estructura estándar de respuesta de error devuelta por los endpoints de la API."""

    detail: str = Field(
        ...,
        description="Mensaje descriptivo de la causa del rechazo o fallo de la operación.",
        examples=["No tiene permisos suficientes para ejecutar esta acción."],
    )


DESCRIPCIONES_ERROR_DEFAULT: Dict[int, str] = {
    400: "Solicitud inválida o incumplimiento de una regla de negocio.",
    401: "No autenticado: token JWT ausente, inválido, expirado o credenciales incorrectas.",
    403: "Acceso denegado: rol no autorizado, cuenta inactiva, falta de asignación a la obra o registro inmutable.",
    404: "Recurso no encontrado.",
    409: "Conflicto de integridad, registro duplicado o violación de candado operativo/presupuestal.",
    422: "Error de validación de esquema o parámetros de entrada.",
    500: "Error interno de configuración o de servidor.",
    502: "Fallo de comunicación o rechazo del microservicio externo de firma electrónica (SAT).",
}


def respuestas_error(
    *codigos: int,
    descripciones: Optional[Mapping[int, str]] = None,
) -> Dict[Union[int, str], Dict[str, Any]]:
    """Construye el mapa `responses` de FastAPI para documentar posibles fallos HTTP.

    Args:
        *codigos: Códigos de estado HTTP de error posibles en el endpoint (ej. 400, 401, 403, 404, 409, 502).
        descripciones: Mapa opcional para sobreescribir o agregar la explicación específica de
            uno o más códigos en el contexto del endpoint.

    Returns:
        Diccionario listo para pasarse al parámetro `responses=` de `@router.get/post/patch/delete`.
    """
    personalizadas = dict(descripciones or {})
    todos_codigos = list(dict.fromkeys([*codigos, *personalizadas.keys()]))
    resultado: Dict[Union[int, str], Dict[str, Any]] = {}
    for codigo in todos_codigos:
        desc = personalizadas.get(
            codigo,
            DESCRIPCIONES_ERROR_DEFAULT.get(codigo, f"Error HTTP {codigo}."),
        )
        resultado[codigo] = {
            "model": ErrorResponse,
            "description": desc,
        }
    return resultado
