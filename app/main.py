"""Punto de entrada principal de la aplicación FastAPI (`ADS_Api_Back`).

Contexto del módulo:
    Configura la instancia central de FastAPI, el ciclo de vida de inicialización de la
    base de datos PostgreSQL (36 tablas en 3NF), las políticas CORS para operación en red
    local (LAN), el middleware de renovación condicionada de tokens JWT (`X-Refreshed-Token`)
    y el montaje de los cuatro routers de dominio bajo el prefijo `/api/v1`.

Acciones principales:
    - `lifespan`: Inicializa el esquema SQLModel al arrancar el servidor.
    - `middleware_refresco_jwt`: Renueva tokens JWT en memoria en peticiones de escritura
      exitosas (`POST`, `PATCH`, `DELETE`) cuando resta menos del umbral configurado.
    - `health_check`: Expone el endpoint raíz `GET /` para monitoreo del servicio.
"""

from contextlib import asynccontextmanager
import os
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from app.core.database import init_db
from app.core.security import refrescar_token_si_corresponde
import app.models_base  # noqa: F401 - Registra las 36 tablas en 3NF estricta en SQLModel.metadata

# Importación de routers por módulo
from app.modules.usuarios_accesos.router import router as usuarios_router
from app.modules.obras_contratos.router import router as obras_router
from app.modules.estimaciones.router import router as estimaciones_router
from app.modules.bitacora_expediente.router import router as bitacora_router

load_dotenv()

_CORS_ORIGINS_DEFAULT = "http://localhost:5173,http://127.0.0.1:5173"
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", _CORS_ORIGINS_DEFAULT).split(",")
    if origin.strip()
]
CORS_LAN_ORIGIN_REGEX = (
    r"^http://(localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|"
    r"172\.(1[6-9]|2\d|3[0-1])\.\d+\.\d+):5173$"
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="API - Sistema Administrador de Obras Públicas (SQLModel 3NF)",
    description=(
        "Backend unificado en 3NF con SQLModel (36 tablas en 3NF estricta): Gestión de Usuarios y Diccionario de Correos, "
        "Obras y Contratos, Estimaciones, Bitácora Inmutable y Reportes de Supervisión con Avance Físico."
    ),
    version="2.0.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def middleware_refresco_jwt(request: Request, call_next):
    """
    Renovación condicionada en memoria (sin consultas extra a BD):
    solo en peticiones autenticadas de escritura (POST, PATCH, DELETE) con respuesta 2xx
    cuyo JWT tenga menos de JWT_REFRESH_THRESHOLD_MINUTES restantes.
    """
    response = await call_next(request)
    if request.method in {"POST", "PATCH", "DELETE"} and 200 <= response.status_code < 300:
        auth_header = request.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            token_actual = auth_header[7:].strip()
            nuevo_token = refrescar_token_si_corresponde(token_actual)
            if nuevo_token:
                response.headers["X-Refreshed-Token"] = nuevo_token
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_origin_regex=CORS_LAN_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Refreshed-Token", "Content-Disposition"],
)

app.include_router(usuarios_router, prefix="/api/v1")
app.include_router(obras_router, prefix="/api/v1")
app.include_router(estimaciones_router, prefix="/api/v1")
app.include_router(bitacora_router, prefix="/api/v1")


@app.get(
    "/",
    tags=["Healthcheck"],
    responses={500: {"description": "Error interno del servidor."}},
)
def health_check():
    """Verifica el estado operativo de la API y lista los módulos de dominio montados."""
    return {
        "estatus": "activo",
        "orm": "SQLModel (3NF - 36 Tablas - 3NF Estricta)",
        "modulos": [
            "usuarios_accesos",
            "obras_contratos",
            "estimaciones",
            "bitacora_expediente"
        ]
    }
