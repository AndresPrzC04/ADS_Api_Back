"""Servicios transversales de criptografía, JWT, firma electrónica y validación de archivos.

Contexto del módulo:
    Implementa los controles de seguridad exigidos por `RNF-SEG-01`, `RNF-SEG-04`,
    `RNF-SEG-05` y `RNF-USA-05`: hashing con `bcrypt` (12 rondas), emisión/decodificación y
    renovación condicionada de tokens JWT, revalidación de credenciales para sellado vía SAT
    y validación de extensiones/tamaño de archivos adjuntos.

Acciones principales:
    - `get_password_hash` / `verify_password`: Gestión segura de contraseñas con bcrypt.
    - `create_access_token` / `decode_access_token` / `refrescar_token_si_corresponde`: Ciclo de vida JWT.
    - `revalidar_credenciales_y_firmar_sat`: Doble autenticación y solicitud de sello SHA-256.
    - `validar_formato_y_tamano_archivo`: Bloqueo de ejecutables y control de tope de 25 MB.
"""

import os
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple
import bcrypt
import jwt
from dotenv import load_dotenv
from fastapi import HTTPException, status
from app.core.sat_client import solicitar_firma_externa
from app.models_base import Usuarios

load_dotenv()

SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError(
        "La variable de entorno SECRET_KEY no está configurada. Defínela en el archivo .env."
    )
ALGORITHM = "HS256"


def _leer_entero_env(nombre: str, default: int) -> int:
    raw = os.getenv(nombre, "").strip()
    if not raw:
        return default
    try:
        valor = int(raw)
        return valor if valor > 0 else default
    except ValueError:
        return default


# RNF-SEG-05: Invalida la sesión tras 20 minutos de inactividad (configurable en .env)
ACCESS_TOKEN_EXPIRE_MINUTES = _leer_entero_env("ACCESS_TOKEN_EXPIRE_MINUTES", 20)
JWT_REFRESH_THRESHOLD_MINUTES = _leer_entero_env("JWT_REFRESH_THRESHOLD_MINUTES", 10)

EXTENSIONES_PROHIBIDAS = {".exe", ".js", ".bat", ".cmd", ".sh", ".ps1", ".php", ".py", ".dll", ".msi"}


def get_password_hash(plain_text: str) -> str:
    """Encripta contraseñas o firmas electrónicas usando bcrypt con factor de costo 12 (RNF-SEG-01)."""
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(plain_text.encode("utf-8"), salt).decode("utf-8")


def verify_password(plain_text: str, hashed_text: str) -> bool:
    """Verifica una contraseña o firma electrónica en texto plano contra su hash."""
    if not hashed_text or not plain_text:
        return False
    return bcrypt.checkpw(plain_text.encode("utf-8"), hashed_text.encode("utf-8"))


def revalidar_credenciales_y_firmar_sat(
    correo_confirmacion: str,
    password_confirmacion: str,
    usuario: Usuarios,
    entidad: str,
    id_referencia: int,
    cadena_original: str,
) -> str:
    """
    RNF-SEG-04: Revalida correo y contraseña del usuario autenticado, verifica que posea un
    RFC válido (12-13 caracteres) y solicita el sello digital SHA-256 al microservicio sat_mock_api.
    """
    if (
        not correo_confirmacion
        or correo_confirmacion.strip().lower() != usuario.correo.strip().lower()
        or not verify_password(password_confirmacion, usuario.password_hash)
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="RNF-SEG-04: Credenciales de confirmación inválidas para firmar electrónicamente.",
        )

    rfc_usuario = (usuario.rfc or "").strip().upper()
    if not rfc_usuario or len(rfc_usuario) < 12 or len(rfc_usuario) > 13:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "RNF-SEG-04: El usuario no cuenta con un RFC válido (12 a 13 caracteres) "
                "para solicitar la firma electrónica ante el SAT."
            ),
        )

    return solicitar_firma_externa(
        rfc=rfc_usuario,
        cadena_original=cadena_original,
        entidad=entidad,
        id_referencia=id_referencia,
    )


def validar_formato_y_tamano_archivo(
    nombre_o_ruta: str,
    extensiones_validas: Tuple[str, ...],
    tamano_bytes: Optional[int] = None,
    max_mb: int = 25
) -> None:
    """
    RNF-REN-01, RNF-USA-05 y RN-SUPT-04.2: Rechaza ejecutables o scripts (.exe, .js, .bat)
    y verifica que el archivo pertenezca a las extensiones permitidas con máximo 25 MB.
    """
    if not nombre_o_ruta:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Debe especificar una ruta o nombre de archivo válido."
        )
    ruta_limpia = nombre_o_ruta.strip().lower().split("?")[0]
    _, ext = os.path.splitext(ruta_limpia)

    if ext in EXTENSIONES_PROHIBIDAS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Archivo rechazado por seguridad. Los scripts o ejecutables ({ext}) están estrictamente prohibidos."
        )

    ext_permitidas_norm = tuple(e.lower() for e in extensiones_validas)
    if ext not in ext_permitidas_norm:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Formato '{ext}' no permitido. Formatos aceptados: {ext_permitidas_norm}"
        )

    limite_bytes = max_mb * 1024 * 1024
    if tamano_bytes is not None and tamano_bytes > limite_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El archivo excede el tamaño máximo permitido de {max_mb} MB."
        )


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire_minutes = _leer_entero_env("ACCESS_TOKEN_EXPIRE_MINUTES", ACCESS_TOKEN_EXPIRE_MINUTES)
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=expire_minutes)
    )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict:
    try:
        return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="La sesión ha expirado por inactividad (20 minutos). Inicie sesión nuevamente.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token de autenticación inválido.",
            headers={"WWW-Authenticate": "Bearer"},
        )


def refrescar_token_si_corresponde(token: str) -> Optional[str]:
    """
    Renovación ligera en memoria (sin consultas a BD):
    si el JWT Bearer es válido y le quedan menos de JWT_REFRESH_THRESHOLD_MINUTES para expirar,
    emite un nuevo token con el tiempo completo configurado en ACCESS_TOKEN_EXPIRE_MINUTES.
    """
    if not token:
        return None
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.InvalidTokenError:
        return None

    exp = payload.get("exp")
    if not isinstance(exp, (int, float)):
        return None

    umbral_min = _leer_entero_env("JWT_REFRESH_THRESHOLD_MINUTES", JWT_REFRESH_THRESHOLD_MINUTES)
    restante_seg = float(exp) - datetime.now(timezone.utc).timestamp()
    if 0 < restante_seg < (umbral_min * 60):
        claims = {k: v for k, v in payload.items() if k not in {"exp", "iat", "nbf"}}
        return create_access_token(claims)
    return None
