"""Configuración del motor SQLAlchemy/SQLModel y proveedor de sesiones de base de datos.

Contexto del módulo:
    Lee `DATABASE_URL` desde el entorno, construye el `engine` global (PostgreSQL en
    operación o SQLite en pruebas unitarias) y expone las utilidades de inicialización y
    gestión transaccional de sesiones por petición HTTP.

Acciones principales:
    - `init_db`: Registra los modelos ORM y crea las tablas faltantes en el motor.
    - `get_session`: Dependencia FastAPI que entrega una `Session` y garantiza su cierre.
"""

import os
from typing import Generator
from dotenv import load_dotenv
from sqlmodel import SQLModel, Session, create_engine

load_dotenv()

# app/core/database.py
DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError(
        "La variable de entorno DATABASE_URL no está configurada. Defínela en el archivo .env."
    )

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, echo=False, connect_args=connect_args)


def init_db() -> None:
    """Crea todas las tablas declaradas en SQLModel."""
    import app.models_base  # noqa: F401
    SQLModel.metadata.create_all(engine)

def get_session() -> Generator[Session, None, None]:
    """Inyección de dependencias para proveer la sesión de base de datos."""
    with Session(engine) as session:
        yield session
